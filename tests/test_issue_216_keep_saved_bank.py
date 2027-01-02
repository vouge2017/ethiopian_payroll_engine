"""Issue #216: approval/uploads must not erase an existing employee's saved bank.

All people, companies, credentials and account numbers in this file are
synthetic test data.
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
from payroll_engine.models import (
    Company,
    Employee,
    PayrollDraft,
    PayrollRun,
    Payslip,
    TaxRule,
    User,
    UserCompany,
)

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
FROZEN_TODAY = date(2027, 1, 15)
BANK_ACCOUNT_ALIAS_HEADERS = (
    'Bank',
    'Account',
    'account_no',
    'bank_account_number',
    'bank_account',
    'Bank Account',
)
CSV_BANK_OR_TELEBIRR_HEADERS = (
    'Bank_or_Telebirr',
    'BANK_OR_TELEBIRR',
    ' bank_or_telebirr',
    'bank_or_telebirr ',
)


def _alias_value(header):
    # The reported fault was an xlsx "Bank" column holding a bank name ("CBE")
    # that overwrote the employee's saved account. Other aliases hold a full
    # account value so a test cannot pass by accidentally ignoring only names.
    return 'CBE' if header == 'Bank' else 'cbe:1000777777777'


class _FrozenDate(date):
    @classmethod
    def today(cls):
        return FROZEN_TODAY


@pytest.fixture(autouse=True)
def terminal_pdf_queue(monkeypatch):
    from unittest.mock import MagicMock

    queue = MagicMock()
    job = MagicMock()
    job.get_status.return_value = 'failed'
    queue.fetch_job.return_value = job
    queue.enqueue.return_value = MagicMock(id='synthetic-failed-job')
    monkeypatch.setattr('payroll_engine.tasks._get_queue', lambda: queue)


@pytest.fixture
def frozen_today(monkeypatch):
    for target in (
        'payroll_engine.payroll_bp.date',
        'payroll_engine.services.payroll_workflow.date',
        'payroll_engine.services.payroll_service.date',
        'payroll_engine.validation.date',
    ):
        monkeypatch.setattr(target, _FrozenDate)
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
                version_name='issue-216-synthetic-rule',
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
        company = Company(name='Issue 216 Synthetic PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(
            company_id=company.id,
            email=f'issue216-{uuid.uuid4().hex[:8]}@example.invalid',
            role='owner',
        )
        owner.set_password(PASSWORD)
        db.session.add(owner)
        db.session.flush()
        db.session.add(UserCompany(user_id=owner.id, company_id=company.id, role='owner'))
        db.session.commit()
        return company.id, owner.id


def _seed_employee(
    app,
    company_id,
    employee_id,
    *,
    bank_account=None,
    bank_or_telebirr='',
    basic='10000',
    allowances='1000',
    tin='1234567890',
):
    with app.app_context():
        employee = Employee(
            company_id=company_id,
            employee_id=employee_id,
            name=f'Synthetic {employee_id}',
            start_date=date(2027, 1, 1),
            basic_salary=Decimal(basic),
            allowances=Decimal(allowances),
            employee_type='monthly',
            tin=tin,
            bank_account=bank_account,
            bank_or_telebirr=bank_or_telebirr,
        )
        db.session.add(employee)
        db.session.commit()
        return employee.id


def _completed_prior_run(app, company_id, employee_pk=None, code=''):
    with app.app_context():
        run = PayrollRun(
            company_id=company_id,
            run_date=date(2026, 12, 1),
            status='completed',
            source='upload',
            period='SYN-216-OLD',
        )
        db.session.add(run)
        db.session.flush()
        run.generate_reference()
        if employee_pk is not None:
            db.session.add(
                Payslip(
                    company_id=company_id,
                    payroll_run_id=run.id,
                    employee_id=employee_pk,
                    gross_salary=Decimal('10000'),
                    tax=Decimal('0'),
                    employee_pension=Decimal('0'),
                    employer_pension=Decimal('0'),
                    net_pay=Decimal('10000'),
                )
            )
        db.session.commit()
        return run.id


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
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(headers)
    writer.writerows(rows)
    return output.getvalue().encode('utf-8')


def _file_payload(kind, extra_headers=(), extra_values=(), code='EMP-216-01', name=None):
    headers = ['employee_id', 'name', 'tin', 'basic_salary', 'allowances', *extra_headers]
    values = [
        code,
        name or f'Synthetic {code}',
        '1234567890',
        10000,
        1000,
        *extra_values,
    ]
    return _file_bytes(kind, headers, [values])


def _upload(client, payload, kind, follow_redirects=True):
    return client.post(
        '/payroll',
        data={'file': (io.BytesIO(payload), f'synthetic.{kind}')},
        content_type='multipart/form-data',
        follow_redirects=follow_redirects,
    )


def _preview(client, payload, kind):
    return client.post(
        '/payroll/api/preview',
        data={'file': (io.BytesIO(payload), f'synthetic.{kind}')},
    )


def _latest_run_id(app, company_id):
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=company_id).order_by(PayrollRun.id.desc()).first()
        assert run is not None
        return run.id


def _approve(client, run_id, **headers):
    return client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers=headers,
        follow_redirects=not headers,
    )


def _saved_employee(app, employee_pk):
    with app.app_context():
        db.session.expire_all()
        employee = db.session.get(Employee, employee_pk)
        return employee.bank_account, employee.bank_or_telebirr


def _assert_saved_fields(app, employee_pk, expected_bank_account, expected_bank_or_telebirr):
    bank_account, bank_or_telebirr = _saved_employee(app, employee_pk)
    assert bank_account == expected_bank_account
    assert bank_or_telebirr == expected_bank_or_telebirr


def _assert_approved_outputs(app, client, company_id, run_id, employee_code, expected_account, forbidden_accounts=()):
    with app.app_context():
        payslip = (
            Payslip.query.join(Employee, Payslip.employee_id == Employee.id)
            .filter(
                Payslip.company_id == company_id,
                Payslip.payroll_run_id == run_id,
                Employee.employee_id == employee_code,
            )
            .one()
        )
        context = payslip.calculation_context or {}
        snapshot = context.get('payment_snapshot') or context.get('employee') or {}
        assert snapshot.get('bank') == expected_account
        payslip_id = payslip.id

    expected_number = expected_account.split(':', 1)[-1]
    expected_channel = expected_account.split(':', 1)[0].lower()

    pdf_response = client.get(f'/payslips/{payslip_id}/download')
    assert pdf_response.status_code == 200, pdf_response.status_code
    assert pdf_response.mimetype == 'application/pdf'
    from pypdf import PdfReader

    text = '\n'.join(page.extract_text() or '' for page in PdfReader(io.BytesIO(pdf_response.data)).pages)
    assert expected_number in text, text
    for forbidden in forbidden_accounts:
        assert forbidden.split(':', 1)[-1] not in text, text

    bank_response = client.get(f'/reports/bank/{run_id}?format=csv&bank={expected_channel}')
    assert bank_response.status_code == 200, bank_response.get_data(as_text=True)[:500]
    assert bank_response.mimetype == 'text/csv'
    rows = list(csv.reader(io.StringIO(bank_response.data.decode('utf-8'))))
    account_numbers = [row[0] for row in rows[1:]]
    assert expected_number in account_numbers, rows
    for forbidden in forbidden_accounts:
        assert forbidden.split(':', 1)[-1] not in account_numbers, rows


@pytest.mark.parametrize(
    ('saved_bank_account', 'saved_bank_or_telebirr', 'expected'),
    [
        ('cbe:1000111111111', '', 'cbe:1000111111111'),
        (None, 'cbe:1000222222222', 'cbe:1000222222222'),
        ('cbe:1000333333333', 'telebirr:0911333333', 'cbe:1000333333333'),
    ],
    ids=['bank_account_only', 'bank_or_telebirr_only', 'both_bank_fields_set'],
)
def test_existing_employee_without_bank_column_uses_and_preserves_saved_bank(
    app, frozen_today, saved_bank_account, saved_bank_or_telebirr, expected
):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account=saved_bank_account,
        bank_or_telebirr=saved_bank_or_telebirr,
    )
    client = _client(app, company_id, user_id)
    payload = _file_payload('csv')

    preview = _preview(client, payload, 'csv')
    body = preview.get_json()
    assert preview.status_code == 200, body
    assert body['warnings'] == []
    assert body['employees'][0]['bank_account'] == expected

    uploaded = _upload(client, payload, 'csv')
    assert uploaded.status_code == 200
    page = uploaded.get_data(as_text=True)
    assert 'No bank/Telebirr details' not in page
    run_id = _latest_run_id(app, company_id)
    with app.app_context():
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run_id).one()
        assert draft.employee_data[0]['bank'] == expected

    approved = _approve(client, run_id)
    assert approved.status_code == 200
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
    _assert_saved_fields(app, employee_pk, saved_bank_account, saved_bank_or_telebirr)
    _assert_approved_outputs(app, client, company_id, run_id, 'EMP-216-01', expected)


def test_existing_employee_with_blank_bank_cell_uses_and_preserves_saved_bank(app, frozen_today):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account='cbe:1000444444444',
        bank_or_telebirr='telebirr:0911444444',
    )
    client = _client(app, company_id, user_id)
    payload = _file_payload('csv', extra_headers=['bank_or_telebirr'], extra_values=[''])

    preview = _preview(client, payload, 'csv')
    body = preview.get_json()
    assert preview.status_code == 200, body
    assert body['warnings'] == []
    assert body['employees'][0]['bank_account'] == 'cbe:1000444444444'

    uploaded = _upload(client, payload, 'csv')
    assert uploaded.status_code == 200
    assert 'No bank/Telebirr details' not in uploaded.get_data(as_text=True)
    run_id = _latest_run_id(app, company_id)

    approved = _approve(client, run_id)
    assert approved.status_code == 200
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
    _assert_saved_fields(app, employee_pk, 'cbe:1000444444444', 'telebirr:0911444444')
    _assert_approved_outputs(
        app,
        client,
        company_id,
        run_id,
        'EMP-216-01',
        'cbe:1000444444444',
        forbidden_accounts=['telebirr:0911444444'],
    )


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_nonblank_file_bank_updates_both_saved_fields(app, frozen_today, kind):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account='cbe:1000555555555',
        bank_or_telebirr='telebirr:0911555555',
    )
    client = _client(app, company_id, user_id)
    payload = _file_payload(
        kind,
        extra_headers=['bank_or_telebirr'],
        extra_values=['cbe:1000999999999'],
    )

    preview = _preview(client, payload, kind)
    body = preview.get_json()
    assert preview.status_code == 200, body
    assert body['employees'][0]['bank_account'] == 'cbe:1000999999999'

    uploaded = _upload(client, payload, kind)
    assert uploaded.status_code == 200
    run_id = _latest_run_id(app, company_id)

    approved = _approve(client, run_id)
    assert approved.status_code == 200
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
    _assert_saved_fields(app, employee_pk, 'cbe:1000999999999', 'cbe:1000999999999')
    _assert_approved_outputs(
        app,
        client,
        company_id,
        run_id,
        'EMP-216-01',
        'cbe:1000999999999',
        forbidden_accounts=['cbe:1000555555555', 'telebirr:0911555555'],
    )


@pytest.mark.parametrize('header', CSV_BANK_OR_TELEBIRR_HEADERS)
def test_csv_bank_or_telebirr_header_variants_read_through_preview_validate_approve(app, frozen_today, header):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account='cbe:1000511111111',
        bank_or_telebirr='telebirr:0911511111',
    )
    client = _client(app, company_id, user_id)
    payload = _file_payload(
        'csv',
        extra_headers=[header],
        extra_values=['cbe:1000999999992'],
    )

    preview = _preview(client, payload, 'csv')
    body = preview.get_json()
    assert preview.status_code == 200, body
    assert body['warnings'] == []
    assert body['employees'][0]['bank_account'] == 'cbe:1000999999992'

    validated = client.post('/payroll/api/validate', data={'preview_token': body['preview_token']})
    vbody = validated.get_json()
    assert validated.status_code == 200, vbody
    assert not any(item['rule_code'] == 'MISSING_BANK' for item in vbody['validation'])
    run_id = vbody['run_id']
    with app.app_context():
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run_id).one()
        row = draft.employee_data[0]
        assert row['bank'] == 'cbe:1000999999992'
        assert row['_bank_file_supplied'] is True

    approved = _approve(client, run_id)
    assert approved.status_code == 200
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
    _assert_saved_fields(app, employee_pk, 'cbe:1000999999992', 'cbe:1000999999992')
    _assert_approved_outputs(
        app,
        client,
        company_id,
        run_id,
        'EMP-216-01',
        'cbe:1000999999992',
        forbidden_accounts=['cbe:1000511111111', 'telebirr:0911511111'],
    )


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_nonblank_bank_or_telebirr_wins_when_bank_alias_also_present(app, frozen_today, kind):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account='cbe:1000588888888',
        bank_or_telebirr='telebirr:0911588888',
    )
    client = _client(app, company_id, user_id)
    payload = _file_payload(
        kind,
        extra_headers=['Bank', 'bank_or_telebirr'],
        extra_values=['CBE', 'cbe:1000999999991'],
    )

    preview = _preview(client, payload, kind)
    body = preview.get_json()
    assert preview.status_code == 200, body
    warnings = ' '.join(body['warnings'])
    assert 'not read' in warnings.lower(), body['warnings']
    assert 'Bank' in warnings
    assert body['employees'][0]['bank_account'] == 'cbe:1000999999991'

    uploaded = _upload(client, payload, kind)
    assert uploaded.status_code == 200
    page = uploaded.get_data(as_text=True)
    assert 'not read' in page.lower()
    assert 'Bank' in page
    run_id = _latest_run_id(app, company_id)

    approved = _approve(client, run_id)
    assert approved.status_code == 200
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
    _assert_saved_fields(app, employee_pk, 'cbe:1000999999991', 'cbe:1000999999991')
    _assert_approved_outputs(
        app,
        client,
        company_id,
        run_id,
        'EMP-216-01',
        'cbe:1000999999991',
        forbidden_accounts=['cbe:1000588888888', 'telebirr:0911588888'],
    )


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('ignored_header', BANK_ACCOUNT_ALIAS_HEADERS)
def test_bank_account_alias_headers_are_reported_not_read_and_change_nothing(app, frozen_today, kind, ignored_header):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account='cbe:1000888888888',
        bank_or_telebirr='telebirr:0911888888',
    )
    client = _client(app, company_id, user_id)
    supplied = _alias_value(ignored_header)
    payload = _file_payload(
        kind,
        extra_headers=[ignored_header],
        extra_values=[supplied],
    )

    preview = _preview(client, payload, kind)
    body = preview.get_json()
    assert preview.status_code == 200, body
    warnings = ' '.join(body['warnings'])
    assert 'not read' in warnings.lower(), body['warnings']
    assert ignored_header in warnings
    assert body['employees'][0]['bank_account'] == 'cbe:1000888888888'

    uploaded = _upload(client, payload, kind)
    assert uploaded.status_code == 200
    page = uploaded.get_data(as_text=True)
    assert 'not read' in page.lower()
    assert f'Column(s) not read: {ignored_header}' in page
    run_id = _latest_run_id(app, company_id)
    with app.app_context():
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run_id).one()
        row = draft.employee_data[0]
        assert row['bank'] == 'cbe:1000888888888'
        assert row['_bank_file_supplied'] is False

    approved = _approve(client, run_id)
    assert approved.status_code == 200
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
    _assert_saved_fields(app, employee_pk, 'cbe:1000888888888', 'telebirr:0911888888')
    forbidden = [supplied] if ':' in supplied else []
    _assert_approved_outputs(
        app,
        client,
        company_id,
        run_id,
        'EMP-216-01',
        'cbe:1000888888888',
        forbidden_accounts=forbidden,
    )


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('ignored_header', BANK_ACCOUNT_ALIAS_HEADERS)
def test_bank_account_alias_headers_never_pay_alias_via_preview_validate_approve(
    app, frozen_today, kind, ignored_header
):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account='cbe:1000988888888',
        bank_or_telebirr='telebirr:0911988888',
    )
    client = _client(app, company_id, user_id)
    supplied = _alias_value(ignored_header)
    payload = _file_payload(
        kind,
        extra_headers=[ignored_header],
        extra_values=[supplied],
    )

    preview = _preview(client, payload, kind)
    body = preview.get_json()
    assert preview.status_code == 200, body
    warnings = ' '.join(body['warnings'])
    assert 'not read' in warnings.lower(), body['warnings']
    assert ignored_header in warnings
    assert body['employees'][0]['bank_account'] == 'cbe:1000988888888'

    validated = client.post('/payroll/api/validate', data={'preview_token': body['preview_token']})
    vbody = validated.get_json()
    assert validated.status_code == 200, vbody
    assert not any(item['rule_code'] == 'MISSING_BANK' for item in vbody['validation'])
    run_id = vbody['run_id']
    with app.app_context():
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run_id).one()
        row = draft.employee_data[0]
        assert row['bank'] == 'cbe:1000988888888'
        assert row['_bank_file_supplied'] is False

    approved = _approve(client, run_id)
    assert approved.status_code == 200
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
    _assert_saved_fields(app, employee_pk, 'cbe:1000988888888', 'telebirr:0911988888')
    forbidden = [supplied] if ':' in supplied else []
    _assert_approved_outputs(
        app,
        client,
        company_id,
        run_id,
        'EMP-216-01',
        'cbe:1000988888888',
        forbidden_accounts=forbidden,
    )


def test_bank_changed_after_upload_is_not_overwritten_and_is_used_at_approval(app, frozen_today):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account='cbe:1000111111111',
        bank_or_telebirr='',
    )
    client = _client(app, company_id, user_id)
    payload = _file_payload('csv')

    uploaded = _upload(client, payload, 'csv')
    assert uploaded.status_code == 200
    run_id = _latest_run_id(app, company_id)

    with app.app_context():
        employee = db.session.get(Employee, employee_pk)
        employee.bank_account = 'cbe:1000123123124'
        employee.bank_or_telebirr = 'telebirr:0911999888'
        db.session.commit()

    approved = _approve(client, run_id)
    assert approved.status_code == 200
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
    _assert_saved_fields(app, employee_pk, 'cbe:1000123123124', 'telebirr:0911999888')
    _assert_approved_outputs(
        app,
        client,
        company_id,
        run_id,
        'EMP-216-01',
        'cbe:1000123123124',
        forbidden_accounts=['cbe:1000111111111'],
    )


def test_use_last_payroll_preserves_saved_bank_fields_and_uses_saved_account(app, frozen_today):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account='cbe:1000244444444',
        bank_or_telebirr='telebirr:0911444444',
    )
    _completed_prior_run(app, company_id, employee_pk=employee_pk, code='EMP-216-01')
    client = _client(app, company_id, user_id)

    preview = client.get('/payroll/api/last-run')
    body = preview.get_json()
    assert preview.status_code == 200, body
    assert body['employees'][0]['bank_account'] == 'cbe:1000244444444'

    validated = client.post('/payroll/api/validate', data={'preview_token': body['preview_token']})
    vbody = validated.get_json()
    assert validated.status_code == 200, vbody
    run_id = vbody['run_id']
    assert not any(item['rule_code'] == 'MISSING_BANK' for item in vbody['validation'])
    with app.app_context():
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run_id).one()
        assert draft.employee_data[0]['bank'] == 'cbe:1000244444444'

    approved = _approve(client, run_id)
    assert approved.status_code == 200
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
    _assert_saved_fields(app, employee_pk, 'cbe:1000244444444', 'telebirr:0911444444')
    _assert_approved_outputs(
        app,
        client,
        company_id,
        run_id,
        'EMP-216-01',
        'cbe:1000244444444',
    )


def test_use_last_payroll_uses_bank_changed_after_preview(app, frozen_today):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account='cbe:1000255555555',
        bank_or_telebirr='telebirr:0911555555',
    )
    _completed_prior_run(app, company_id, employee_pk=employee_pk, code='EMP-216-01')
    client = _client(app, company_id, user_id)

    preview = client.get('/payroll/api/last-run')
    body = preview.get_json()
    assert preview.status_code == 200, body
    validated = client.post('/payroll/api/validate', data={'preview_token': body['preview_token']})
    vbody = validated.get_json()
    assert validated.status_code == 200, vbody
    run_id = vbody['run_id']

    with app.app_context():
        employee = db.session.get(Employee, employee_pk)
        employee.bank_account = 'cbe:1000266666666'
        employee.bank_or_telebirr = 'telebirr:0911666666'
        db.session.commit()

    approved = _approve(client, run_id)
    assert approved.status_code == 200
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
    _assert_saved_fields(app, employee_pk, 'cbe:1000266666666', 'telebirr:0911666666')
    _assert_approved_outputs(
        app,
        client,
        company_id,
        run_id,
        'EMP-216-01',
        'cbe:1000266666666',
        forbidden_accounts=['cbe:1000255555555'],
    )


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('ignored_header', ['bank_account', 'Bank'])
def test_new_employee_with_ignored_bank_account_header_is_blocked_missing_bank(app, frozen_today, kind, ignored_header):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload = _file_payload(
        kind,
        extra_headers=[ignored_header],
        extra_values=['CBE' if ignored_header == 'Bank' else 'cbe:1000123456789'],
        code='EMP-216-NEW',
    )

    preview = _preview(client, payload, kind)
    body = preview.get_json()
    assert preview.status_code == 200, body
    assert 'not read' in ' '.join(body['warnings']).lower()
    assert body['employees'][0]['bank_account'] == ''

    uploaded = _upload(client, payload, kind)
    assert uploaded.status_code == 200
    page = uploaded.get_data(as_text=True)
    assert 'No bank/Telebirr details' in page
    assert 'not read' in page.lower()
    run_id = _latest_run_id(app, company_id)

    approved = _approve(client, run_id, **{'X-Approval-Outcome': 'json'})
    assert approved.status_code == 409, approved.get_data(as_text=True)
    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        assert run.status != 'completed'
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 0


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
def test_existing_employee_without_saved_or_file_bank_is_blocked_missing_bank(app, frozen_today, kind):
    company_id, user_id = _seed_company(app)
    _seed_employee(app, company_id, 'EMP-216-01', bank_account=None, bank_or_telebirr='')
    client = _client(app, company_id, user_id)
    payload = _file_payload(kind)

    preview = _preview(client, payload, kind)
    body = preview.get_json()
    assert preview.status_code == 200, body
    assert body['employees'][0]['bank_account'] == ''

    validated = client.post('/payroll/api/validate', data={'preview_token': body['preview_token']})
    vbody = validated.get_json()
    assert validated.status_code == 200, vbody
    assert any(item['rule_code'] == 'MISSING_BANK' for item in vbody['validation'])
    assert vbody['summary']['blocks'] >= 1
    run_id = vbody['run_id']

    approved = _approve(client, run_id, **{'X-Approval-Outcome': 'json'})
    assert approved.status_code == 409, approved.get_data(as_text=True)
    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        assert run.status != 'completed'
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 0


@pytest.mark.parametrize(
    ('has_employee', 'code'),
    [(False, 'EMP-216-NEW'), (True, 'EMP-216-01')],
    ids=['new_employee', 'existing_nothing_saved'],
)
@pytest.mark.parametrize('flow', ['upload', 'preview_validate'])
def test_missing_bank_without_saved_account_uses_normal_block_refusal(app, frozen_today, has_employee, code, flow):
    company_id, user_id = _seed_company(app)
    if has_employee:
        _seed_employee(app, company_id, code, bank_account=None, bank_or_telebirr='')
    client = _client(app, company_id, user_id)
    payload = _file_payload('csv', code=code)

    if flow == 'upload':
        uploaded = _upload(client, payload, 'csv')
        assert uploaded.status_code == 200
        page = uploaded.get_data(as_text=True)
        assert 'No bank/Telebirr details' in page
        run_id = _latest_run_id(app, company_id)
    else:
        preview = _preview(client, payload, 'csv')
        body = preview.get_json()
        assert preview.status_code == 200, body
        assert body['employees'][0]['bank_account'] == ''
        validated = client.post('/payroll/api/validate', data={'preview_token': body['preview_token']})
        vbody = validated.get_json()
        assert validated.status_code == 200, vbody
        missing_bank = [item for item in vbody['validation'] if item['rule_code'] == 'MISSING_BANK']
        assert missing_bank, vbody['validation']
        assert 'No bank/Telebirr details' in missing_bank[0]['message']
        run_id = vbody['run_id']

    approved = _approve(client, run_id, **{'X-Approval-Outcome': 'json'})
    assert approved.status_code == 409, approved.get_data(as_text=True)
    message = approved.get_json().get('message', '')
    lowered = message.lower()
    assert 'no longer has one' not in lowered, message
    assert 'used the saved bank account' not in lowered, message
    assert 'block' in lowered or 'no bank/telebirr details' in lowered, message
    with app.app_context():
        db.session.expire_all()
        run = db.session.get(PayrollRun, run_id)
        assert run.status != 'completed'
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 0


def test_process_payroll_missing_bank_without_saved_account_uses_normal_message(app, frozen_today):
    from helpers import salary_change_credentials

    from payroll_engine.services.payroll_service import process_payroll

    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)
    payload = _file_payload('csv', code='EMP-216-NEW')

    uploaded = _upload(client, payload, 'csv')
    assert uploaded.status_code == 200
    run_id = _latest_run_id(app, company_id)

    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        owner = db.session.get(User, user_id)
        result = process_payroll(
            run=run,
            company_id=company_id,
            user_id=user_id,
            user_email=owner.email,
            request_ip='127.0.0.1',
            salary_credentials=salary_change_credentials(PASSWORD),
        )
        assert result.success is False
        message = result.message or ''
        lowered = message.lower()
        assert 'no longer has one' not in lowered, message
        assert 'used the saved bank account' not in lowered, message
        assert 'no bank/telebirr details' in lowered, message
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 0


@pytest.mark.parametrize('kind', ['csv', 'xlsx'])
@pytest.mark.parametrize('flow', ['upload', 'preview_validate'])
def test_saved_bank_removed_before_approval_refuses_with_missing_bank_message(app, frozen_today, kind, flow):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account='cbe:1000111111111',
        bank_or_telebirr='telebirr:0911111111',
    )
    client = _client(app, company_id, user_id)
    payload = _file_payload(kind)

    if flow == 'upload':
        uploaded = _upload(client, payload, kind)
        assert uploaded.status_code == 200
        run_id = _latest_run_id(app, company_id)
    else:
        preview = _preview(client, payload, kind)
        body = preview.get_json()
        assert preview.status_code == 200, body
        assert body['employees'][0]['bank_account'] == 'cbe:1000111111111'
        validated = client.post('/payroll/api/validate', data={'preview_token': body['preview_token']})
        vbody = validated.get_json()
        assert validated.status_code == 200, vbody
        assert not any(item['rule_code'] == 'MISSING_BANK' for item in vbody['validation'])
        run_id = vbody['run_id']

    with app.app_context():
        employee = db.session.get(Employee, employee_pk)
        employee.bank_account = None
        employee.bank_or_telebirr = ''
        db.session.commit()

    approved = _approve(client, run_id, **{'X-Approval-Outcome': 'json'})
    assert approved.status_code == 409, approved.get_data(as_text=True)
    response_body = approved.get_json()
    message = response_body.get('message', '')
    assert 'no bank/telebirr details' in message.lower(), response_body
    assert 'EMP-216-01' in message
    with app.app_context():
        db.session.expire_all()
        run = db.session.get(PayrollRun, run_id)
        assert run.status != 'completed'
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 0
        employee = db.session.get(Employee, employee_pk)
        assert not employee.bank_account
        assert not employee.bank_or_telebirr


def test_use_last_payroll_refuses_approval_when_saved_bank_removed(app, frozen_today):
    company_id, user_id = _seed_company(app)
    employee_pk = _seed_employee(
        app,
        company_id,
        'EMP-216-01',
        bank_account='cbe:1000311111111',
        bank_or_telebirr='telebirr:0913111111',
    )
    _completed_prior_run(app, company_id, employee_pk=employee_pk, code='EMP-216-01')
    client = _client(app, company_id, user_id)

    preview = client.get('/payroll/api/last-run')
    body = preview.get_json()
    assert preview.status_code == 200, body
    assert body['employees'][0]['bank_account'] == 'cbe:1000311111111'
    validated = client.post('/payroll/api/validate', data={'preview_token': body['preview_token']})
    vbody = validated.get_json()
    assert validated.status_code == 200, vbody
    assert not any(item['rule_code'] == 'MISSING_BANK' for item in vbody['validation'])
    run_id = vbody['run_id']

    with app.app_context():
        employee = db.session.get(Employee, employee_pk)
        employee.bank_account = None
        employee.bank_or_telebirr = ''
        db.session.commit()

    approved = _approve(client, run_id, **{'X-Approval-Outcome': 'json'})
    assert approved.status_code == 409, approved.get_data(as_text=True)
    response_body = approved.get_json()
    message = response_body.get('message', '')
    assert 'no bank/telebirr details' in message.lower(), response_body
    assert 'EMP-216-01' in message
    with app.app_context():
        db.session.expire_all()
        run = db.session.get(PayrollRun, run_id)
        assert run.status != 'completed'
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 0
