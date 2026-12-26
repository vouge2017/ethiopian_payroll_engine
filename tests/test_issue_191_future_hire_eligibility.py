"""Issue #191: future hires must not be paid in earlier payroll runs.

All people, companies and amounts in this file are synthetic test data.
"""

import os
import sys
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')
os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 64)

from payroll_engine import create_app, db
from payroll_engine.models import (
    Company,
    Employee,
    EmployeeDeduction,
    PayrollDraft,
    PayrollPreview,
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
WORKSHEET_MONTH = date(2026, 11, 1)
WORKSHEET_END = date(2026, 11, 30)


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
                version_name='issue-191-synthetic-rule',
                effective_date=date(1900, 1, 1),
                status='active',
                rules_json=RULES,
            )
        )
        db.session.commit()
        yield application
        db.session.remove()
        db.drop_all()


def _seed_company(app, name='Issue 191 Synthetic PLC'):
    with app.app_context():
        company = Company(name=name, country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='issue191-owner@example.invalid', role='owner')
        owner.set_password(PASSWORD)
        db.session.add(owner)
        db.session.flush()
        db.session.add(UserCompany(user_id=owner.id, company_id=company.id, role='owner'))
        db.session.commit()
        return company.id, owner.id


def _add_employee(
    app,
    company_id,
    employee_id,
    name=None,
    *,
    start_date=None,
    basic='10000',
    allowances='0',
    tin='1234567890',
    bank='cbe:1000123456789',
):
    with app.app_context():
        employee = Employee(
            company_id=company_id,
            employee_id=employee_id,
            name=name or f'Synthetic {employee_id}',
            start_date=start_date,
            basic_salary=Decimal(str(basic)),
            allowances=Decimal(str(allowances)),
            employee_type='monthly',
            tin=tin,
            bank_or_telebirr=bank,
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


def _csv(rows, *, header=None):
    header = header or [
        'employee_id',
        'name',
        'basic_salary',
        'allowances',
        'tin',
        'bank_account',
        'start_date',
    ]
    lines = [','.join(header)]
    for row in rows:
        lines.append(','.join(str(row.get(column, '')) for column in header))
    return ('\n'.join(lines) + '\n').encode('utf-8')


def _flash_text(client):
    with client.session_transaction() as session:
        return ' | '.join(message for _, message in session.get('_flashes', []))


def _review(app, client, start=WORKSHEET_MONTH, *, refresh_run_id=None):
    data = {'period_start': start.isoformat()}
    if refresh_run_id is not None:
        data['refresh_run_id'] = str(refresh_run_id)
    return client.post('/payroll/spreadsheet/review', data=data)


def _run_id_from(response):
    assert response.status_code == 302, response.get_data(as_text=True)
    path = response.headers['Location'].split('?', 1)[0]
    for part in reversed(path.split('/')):
        if part.isdigit():
            return int(part)
    raise AssertionError(f'No payroll run id in redirect location: {path!r}')


def _draft_ids(app, company_id, run_id):
    with app.app_context():
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run_id).one()
        return {row['id'] for row in draft.employee_data}


def test_worksheet_includes_on_or_before_period_end_and_reports_future_hire(app):
    company_id, user_id = _seed_company(app)
    _add_employee(app, company_id, 'FUT-LATE', 'Synthetic Late Hire', start_date=date(2026, 12, 1))
    _add_employee(app, company_id, 'OK-LAST', 'Synthetic Last Day', start_date=WORKSHEET_END)
    _add_employee(app, company_id, 'OK-PAST', 'Synthetic Already Hired', start_date=date(2026, 10, 1))
    _add_employee(app, company_id, 'OK-NONE', 'Synthetic No Start', start_date=None)
    _add_employee(app, company_id, 'OK-MONTH', 'Synthetic Starts This Month', start_date=date(2026, 11, 10))

    from payroll_engine.services.worksheet_review import calculate_rows

    with app.app_context():
        rows = calculate_rows(company_id, WORKSHEET_MONTH)
        by_id = {row['id']: row for row in rows}
        assert set(by_id) == {'OK-LAST', 'OK-PAST', 'OK-NONE', 'OK-MONTH'}
        assert 'FUT-LATE' not in by_id
        assert Decimal(str(by_id['OK-LAST']['gross'])) == Decimal('10000.00')

    client = _client(app, company_id, user_id)
    response = _review(app, client)
    run_id = _run_id_from(response)
    assert _draft_ids(app, company_id, run_id) == {'OK-LAST', 'OK-PAST', 'OK-NONE', 'OK-MONTH'}

    page = client.get(f'/payroll/runs/{run_id}/review').get_data(as_text=True)
    assert 'Synthetic Late Hire' in page
    assert 'FUT-LATE' in page
    assert '2026-12-01' in page
    assert '2026-11-30' in page
    assert 'after' in page.lower()


def test_worksheet_no_eligible_employees_shows_message_and_saves_no_run(app):
    company_id, user_id = _seed_company(app)
    _add_employee(app, company_id, 'FUT-ONLY', 'Synthetic Only Future', start_date=date(2026, 12, 5))

    client = _client(app, company_id, user_id)
    page = client.get('/payroll/spreadsheet', query_string={'period_start': WORKSHEET_MONTH.isoformat()})
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'Synthetic Only Future' in html
    assert 'FUT-ONLY' in html
    assert 'after' in html.lower()

    response = _review(app, client)
    assert response.status_code == 400
    body = response.get_data(as_text=True)
    assert 'Synthetic Only Future' in body or 'Synthetic Only Future' in _flash_text(client)
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0


def test_upload_preview_checks_saved_and_file_start_dates(app):
    company_id, user_id = _seed_company(app)
    today = date.today()
    _add_employee(app, company_id, 'FUT-SAVED', 'Synthetic Saved Future', start_date=today + timedelta(days=10))
    _add_employee(app, company_id, 'FUT-FILE', 'Synthetic File Future', start_date=None)
    _add_employee(app, company_id, 'OK-TODAY', 'Synthetic Starts Today', start_date=today)
    _add_employee(app, company_id, 'OK-NONE', 'Synthetic Missing Start', start_date=None)

    payload = _csv(
        [
            {
                'employee_id': 'FUT-SAVED',
                'name': 'Synthetic Saved Future',
                'basic_salary': '10000',
                'allowances': '0',
                'start_date': '',
            },
            {
                'employee_id': 'FUT-FILE',
                'name': 'Synthetic File Future',
                'basic_salary': '9000',
                'allowances': '0',
                'start_date': (today + timedelta(days=5)).isoformat(),
            },
            {
                'employee_id': 'OK-TODAY',
                'name': 'Synthetic Starts Today',
                'basic_salary': '8000',
                'allowances': '0',
                'start_date': today.isoformat(),
            },
            {
                'employee_id': 'OK-NONE',
                'name': 'Synthetic Missing Start',
                'basic_salary': '7000',
                'allowances': '0',
                'start_date': '',
            },
        ]
    )
    client = _client(app, company_id, user_id)
    response = client.post('/payroll/api/preview', data={'file': (BytesIO(payload), 'synthetic.csv')})
    data = response.get_json()
    assert response.status_code == 200
    assert data['ok'] is True
    assert data['employee_count'] == 2
    assert {row['id'] for row in data['employees']} == {'OK-TODAY', 'OK-NONE'}
    excluded = {row['employee_id']: row for row in data['excluded_employees']}
    assert set(excluded) == {'FUT-SAVED', 'FUT-FILE'}
    assert 'after' in excluded['FUT-SAVED']['reason'].lower()
    assert 'Synthetic Saved Future' in excluded['FUT-SAVED']['reason']
    assert (today + timedelta(days=5)).isoformat() in excluded['FUT-FILE']['reason']

    validation = client.post('/payroll/api/validate', data={'preview_token': data['preview_token']})
    validated = validation.get_json()
    assert validation.status_code == 200 and validated['ok'] is True
    run_id = validated['run_id']
    assert _draft_ids(app, company_id, run_id) == {'OK-TODAY', 'OK-NONE'}


def test_upload_route_reports_excluded_and_saves_only_eligible(app):
    company_id, user_id = _seed_company(app)
    today = date.today()
    _add_employee(app, company_id, 'OK-UPLOAD', 'Synthetic Upload Eligible', start_date=today)
    _add_employee(app, company_id, 'FUT-UPLOAD', 'Synthetic Upload Future', start_date=today + timedelta(days=30))
    payload = _csv(
        [
            {
                'employee_id': 'OK-UPLOAD',
                'name': 'Synthetic Upload Eligible',
                'basic_salary': '10000',
                'allowances': '0',
                'start_date': '',
            },
            {
                'employee_id': 'FUT-UPLOAD',
                'name': 'Synthetic Upload Future',
                'basic_salary': '10000',
                'allowances': '0',
                'start_date': '',
            },
        ]
    )
    client = _client(app, company_id, user_id)
    response = client.post(
        '/payroll',
        data={'file': (BytesIO(payload), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'Synthetic Upload Future' in html
    assert (today + timedelta(days=30)).isoformat() in html
    with app.app_context():
        runs = PayrollRun.query.filter_by(company_id=company_id).all()
        assert len(runs) == 1
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=runs[0].id).one()
        assert [row['id'] for row in draft.employee_data] == ['OK-UPLOAD']


def test_upload_all_ineligible_saves_no_run(app):
    company_id, user_id = _seed_company(app)
    future = date.today() + timedelta(days=20)
    _add_employee(app, company_id, 'FUT-ALL', 'Synthetic All Future Upload', start_date=future)
    payload = _csv(
        [
            {
                'employee_id': 'FUT-ALL',
                'name': 'Synthetic All Future Upload',
                'basic_salary': '10000',
                'allowances': '0',
                'start_date': '',
            }
        ]
    )
    client = _client(app, company_id, user_id)
    preview = client.post('/payroll/api/preview', data={'file': (BytesIO(payload), 'synthetic.csv')})
    preview_data = preview.get_json()
    assert preview.status_code == 400
    assert preview_data['ok'] is False
    assert 'Synthetic All Future Upload' in preview_data['error']
    assert 'after' in preview_data['error'].lower()

    upload = client.post(
        '/payroll',
        data={'file': (BytesIO(payload), 'synthetic.csv')},
        content_type='multipart/form-data',
        follow_redirects=False,
    )
    assert upload.status_code == 302
    flash_text = _flash_text(client)
    assert 'Synthetic All Future Upload' in flash_text
    assert 'after' in flash_text.lower()
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0


def test_use_last_payroll_excludes_future_hire_and_reports(app):
    company_id, user_id = _seed_company(app)
    today = date.today()
    stay_id = _add_employee(app, company_id, 'LAST-OK', 'Synthetic Last Eligible', start_date=today)
    future_id = _add_employee(app, company_id, 'LAST-FUT', 'Synthetic Last Future', start_date=today)
    with app.app_context():
        run = PayrollRun(
            company_id=company_id,
            run_date=today - timedelta(days=30),
            status='completed',
            source='upload',
            period='SYN-LAST',
            reference='SYN-LAST-001',
        )
        db.session.add(run)
        db.session.flush()
        for emp_id, _eid, _name, salary in (
            (stay_id, 'LAST-OK', 'Synthetic Last Eligible', Decimal('10000')),
            (future_id, 'LAST-FUT', 'Synthetic Last Future', Decimal('8000')),
        ):
            db.session.add(
                Payslip(
                    company_id=company_id,
                    payroll_run_id=run.id,
                    employee_id=emp_id,
                    gross_salary=salary,
                    tax=Decimal('0'),
                    employee_pension=Decimal('700'),
                    employer_pension=Decimal('1100'),
                    net_pay=salary - Decimal('700'),
                )
            )
        db.session.add(
            PayrollDraft(
                company_id=company_id,
                payroll_run_id=run.id,
                employee_data=[
                    {
                        'id': 'LAST-OK',
                        'name': 'Synthetic Last Eligible',
                        'basic': 10000,
                        'allowances': 0,
                        'bank_account': 'cbe:1000123456789',
                    },
                    {
                        'id': 'LAST-FUT',
                        'name': 'Synthetic Last Future',
                        'basic': 8000,
                        'allowances': 0,
                        'bank_account': 'cbe:1000123456789',
                    },
                ],
            )
        )
        future_emp = db.session.get(Employee, future_id)
        future_emp.start_date = today + timedelta(days=15)
        db.session.commit()

    client = _client(app, company_id, user_id)
    response = client.get('/payroll/api/last-run')
    data = response.get_json()
    assert response.status_code == 200 and data['ok'] is True
    assert data['employee_count'] == 1
    assert [row['id'] for row in data['employees']] == ['LAST-OK']
    assert len(data['excluded_employees']) == 1
    excluded = data['excluded_employees'][0]
    assert excluded['employee_id'] == 'LAST-FUT'
    assert excluded['name'] == 'Synthetic Last Future'
    assert 'after' in excluded['reason'].lower()
    with app.app_context():
        preview = PayrollPreview.query.filter_by(company_id=company_id).one()
        assert [row['id'] for row in preview.employee_data] == ['LAST-OK']


def test_use_last_payroll_all_ineligible_returns_message_and_saves_no_preview(app):
    company_id, user_id = _seed_company(app)
    today = date.today()
    future_id = _add_employee(app, company_id, 'LAST-ONLY', 'Synthetic Last Only Future', start_date=today)
    with app.app_context():
        run = PayrollRun(
            company_id=company_id,
            run_date=today - timedelta(days=30),
            status='completed',
            source='upload',
            period='SYN-ONLY',
            reference='SYN-ONLY-001',
        )
        db.session.add(run)
        db.session.flush()
        db.session.add(
            Payslip(
                company_id=company_id,
                payroll_run_id=run.id,
                employee_id=future_id,
                gross_salary=Decimal('8000'),
                tax=Decimal('0'),
                employee_pension=Decimal('560'),
                employer_pension=Decimal('880'),
                net_pay=Decimal('7440'),
            )
        )
        db.session.add(
            PayrollDraft(
                company_id=company_id,
                payroll_run_id=run.id,
                employee_data=[
                    {
                        'id': 'LAST-ONLY',
                        'name': 'Synthetic Last Only Future',
                        'basic': 8000,
                        'allowances': 0,
                        'bank_account': 'cbe:1000123456789',
                    }
                ],
            )
        )
        emp = db.session.get(Employee, future_id)
        emp.start_date = today + timedelta(days=15)
        db.session.commit()

    client = _client(app, company_id, user_id)
    response = client.get('/payroll/api/last-run')
    data = response.get_json()
    assert response.status_code in (400, 404)
    assert data['ok'] is False
    assert 'Synthetic Last Only Future' in data['error']
    assert 'after' in data['error'].lower()
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0


def test_changed_start_date_blocks_approval_until_review_refreshed_then_outputs_exclude_future(app):
    company_id, user_id = _seed_company(app)
    stay_id = _add_employee(app, company_id, 'STAY-191', 'Synthetic Stays Eligible', start_date=date(2026, 11, 1))
    changed_id = _add_employee(app, company_id, 'CHANGE-191', 'Synthetic Changed Start', start_date=date(2026, 11, 1))
    with app.app_context():
        deduction = EmployeeDeduction(
            company_id=company_id,
            employee_id=stay_id,
            deduction_type='cost_sharing',
            label='Synthetic Future Recovery',
            amount_mode='fixed',
            amount=Decimal('500'),
            tracking_mode='declining',
            total_to_recover=Decimal('6000'),
            remaining_balance=Decimal('6000'),
            start_date=date(2026, 11, 1),
            is_active=True,
            created_by=user_id,
        )
        db.session.add(deduction)
        db.session.flush()
        deduction_id = deduction.id
        db.session.commit()

    client = _client(app, company_id, user_id)
    response = _review(app, client)
    run_id = _run_id_from(response)
    assert _draft_ids(app, company_id, run_id) == {'STAY-191', 'CHANGE-191'}

    with app.app_context():
        changed = db.session.get(Employee, changed_id)
        changed.start_date = date(2026, 12, 10)
        db.session.commit()

    blocked = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        follow_redirects=True,
    )
    assert blocked.status_code == 200
    body = blocked.get_data(as_text=True)
    assert 'prepare the review again' in body.lower()
    with app.app_context():
        assert Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).count() == 0
        run = db.session.get(PayrollRun, run_id)
        assert run.status == 'review'
        deduction = db.session.get(EmployeeDeduction, deduction_id)
        assert deduction.remaining_balance == Decimal('6000')

    refreshed = _review(app, client, refresh_run_id=run_id)
    assert refreshed.status_code == 302
    assert _draft_ids(app, company_id, run_id) == {'STAY-191'}
    page = client.get(f'/payroll/runs/{run_id}/review').get_data(as_text=True)
    assert 'Synthetic Changed Start' in page
    assert 'after' in page.lower()

    approved = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        follow_redirects=True,
    )
    assert approved.status_code == 200
    assert 'Payroll approved' in approved.get_data(as_text=True)
    with app.app_context():
        payslips = Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).all()
        assert {db.session.get(Employee, payslip.employee_id).employee_id for payslip in payslips} == {'STAY-191'}
        assert db.session.get(PayrollRun, run_id).status == 'completed'

    register = client.get(f'/payroll/register?run_id={run_id}')
    assert register.status_code == 200
    register_html = register.get_data(as_text=True)
    assert 'Synthetic Stays Eligible' in register_html
    assert 'Synthetic Changed Start' not in register_html
    assert 'CHANGE-191' not in register_html

    bank = client.get(f'/reports/bank/{run_id}?format=csv&bank=cbe')
    assert bank.status_code == 200
    bank_text = bank.get_data(as_text=True)
    assert 'STAY-191' in bank_text or 'Synthetic Stays Eligible' in bank_text
    assert 'CHANGE-191' not in bank_text

    import openpyxl

    for route in (f'/reports/erca/{run_id}', f'/reports/pension/{run_id}'):
        report = client.get(route)
        assert report.status_code == 200
        workbook = openpyxl.load_workbook(BytesIO(report.data), data_only=True)
        cells = [
            str(cell.value)
            for sheet in workbook.worksheets
            for row in sheet.iter_rows()
            for cell in row
            if cell.value is not None
        ]
        joined = ' '.join(cells)
        assert 'Synthetic Stays Eligible' in joined or 'STAY-191' in joined
        assert 'Synthetic Changed Start' not in joined
        assert 'CHANGE-191' not in joined


def test_historical_import_excludes_future_hire_for_imported_month(app):
    company_id, user_id = _seed_company(app)
    _add_employee(app, company_id, 'HIST-OK', 'Synthetic History Eligible', start_date=date(2026, 1, 1))
    _add_employee(app, company_id, 'HIST-FUT', 'Synthetic History Future', start_date=date(2026, 7, 15))
    payload = (
        b'employee_id,month,year,basic_salary,allowances,gross,tax,pension,net\n'
        b'HIST-OK,6,2026,10000,0,10000,1000,700,8300\n'
        b'HIST-FUT,6,2026,10000,0,10000,1000,700,8300\n'
    )
    client = _client(app, company_id, user_id)
    response = client.post(
        '/payroll/import',
        data={'file': (BytesIO(payload), 'synthetic.csv')},
        content_type='multipart/form-data',
        follow_redirects=True,
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True)
    assert 'Synthetic History Future' in body
    assert 'after' in body.lower()
    with app.app_context():
        payslips = Payslip.query.filter_by(company_id=company_id).all()
        employee_ids = {db.session.get(Employee, payslip.employee_id).employee_id for payslip in payslips}
        assert employee_ids == {'HIST-OK'}


def test_proactive_draft_excludes_future_hire(app):
    from payroll_engine.services.proactive import prepare_monthly_draft

    company_id, _user_id = _seed_company(app)
    today = date.today()
    _add_employee(app, company_id, 'PRO-OK', 'Synthetic Proactive Eligible', start_date=today)
    _add_employee(app, company_id, 'PRO-FUT', 'Synthetic Proactive Future', start_date=today + timedelta(days=5))
    result = prepare_monthly_draft(company_id)
    assert result is not None
    with app.app_context():
        runs = PayrollRun.query.filter_by(company_id=company_id).all()
        assert len(runs) == 1
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=runs[0].id).one()
        assert [row['id'] for row in draft.employee_data] == ['PRO-OK']
        assert result['excluded_employees'][0]['employee_id'] == 'PRO-FUT'


def test_proactive_draft_none_when_all_future(app):
    from payroll_engine.services.proactive import prepare_monthly_draft

    company_id, _user_id = _seed_company(app)
    _add_employee(
        app, company_id, 'PRO-ONLY', 'Synthetic Proactive Only Future', start_date=date.today() + timedelta(days=5)
    )
    result = prepare_monthly_draft(company_id)
    assert result is None
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0
