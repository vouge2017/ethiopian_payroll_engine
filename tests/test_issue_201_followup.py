"""Issue #201 follow-up: pay-month-end refusal, Use Last Payroll, rejection page, window pins.

All companies, employees, credentials and amounts here are synthetic.
"""

import io
import os
import sys
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')
os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 64)

from payroll_engine import create_app, db
from payroll_engine.models import (
    Company,
    Employee,
    Leave,
    PayrollDraft,
    PayrollPreview,
    PayrollRun,
    Payslip,
    TaxRule,
    TenantQuery,
    User,
    UserCompany,
)
from payroll_engine.services.worksheet_review import calculate_rows

PASSWORD = 'Test1234!'
FROZEN_TODAY = date(2026, 9, 15)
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


class _FrozenDate(date):
    @classmethod
    def today(cls):
        return FROZEN_TODAY


@pytest.fixture
def frozen_today(monkeypatch):
    for target in (
        'payroll_engine.payroll_bp.date',
        'payroll_engine.services.payroll_workflow.date',
        'payroll_engine.services.payroll_service.date',
        'payroll_engine.services.worksheet_review.date',
        'payroll_engine.validation.date',
    ):
        monkeypatch.setattr(target, _FrozenDate)
    return FROZEN_TODAY


@pytest.fixture
def app(tmp_path):
    application = create_app()
    application.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
        UPLOAD_FOLDER=str(tmp_path / 'uploads'),
    )
    os.makedirs(application.config['UPLOAD_FOLDER'], exist_ok=True)
    with application.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='issue-201-followup-synthetic-rule',
                effective_date=date(1900, 1, 1),
                status='active',
                rules_json=RULES,
            )
        )
        db.session.commit()
        TenantQuery.register_model(Employee)
        yield application
        db.session.remove()
        db.drop_all()


@pytest.fixture
def company_user(app):
    with app.app_context():
        company = Company(name='Issue 201 Follow-up PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='issue201b-owner@example.invalid', role='owner')
        owner.set_password(PASSWORD)
        db.session.add(owner)
        db.session.flush()
        db.session.add(UserCompany(user_id=owner.id, company_id=company.id, role='owner'))
        db.session.commit()
        return company.id, owner.id


@pytest.fixture
def client(app, company_user):
    company_id, user_id = company_user
    test_client = app.test_client()
    with test_client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id
    return test_client


CSV = (
    b'employee_id,name,basic_salary,allowances,tin,bank_or_telebirr\n'
    b'SICK-001,Synthetic Sick Leave Person,9000,0,1234567890,cbe:1000123456789\n'
)
JSON_HEADERS = {'X-Approval-Outcome': 'json'}


def _employee(company_id):
    employee = Employee(
        company_id=company_id,
        employee_id='SICK-001',
        name='Synthetic Sick Leave Person',
        start_date=date(2020, 1, 1),
        basic_salary=Decimal('9000'),
        allowances=Decimal('0'),
        employee_type='monthly',
        tin='1234567890',
        bank_or_telebirr='cbe:1000123456789',
    )
    db.session.add(employee)
    db.session.commit()
    return employee.id


def _leave(company_id, employee_id, leave_type, start, end, *, approved_at=None, user_id=None):
    leave = Leave(
        company_id=company_id,
        employee_id=employee_id,
        leave_type=leave_type,
        start_date=start,
        end_date=end,
        days_requested=(end - start).days + 1,
        status='approved',
        approved_by=user_id,
        approved_at=approved_at,
    )
    db.session.add(leave)
    db.session.commit()
    return leave


def _worksheet_reduction(company_id, start):
    row = next(row for row in calculate_rows(company_id, start) if row['id'] == 'SICK-001')
    return Decimal(str(row['sick_leave_reduction']))


@pytest.mark.parametrize('leave_type', ['sick', 'unpaid'])
def test_file_upload_refuses_leave_later_in_pay_month(app, client, company_user, frozen_today, leave_type):
    company_id, user_id = company_user
    with app.app_context():
        emp_id = _employee(company_id)
        # Leave starts after the upload day (15 Sep) but inside the pay month.
        _leave(company_id, emp_id, leave_type, date(2026, 9, 20), date(2026, 9, 25), user_id=user_id)

    response = client.post(
        '/payroll',
        data={'file': (io.BytesIO(CSV), 'synthetic.csv')},
        content_type='multipart/form-data',
        follow_redirects=True,
    )
    body = response.get_data(as_text=True).lower()
    assert f'approved {leave_type} leave' in body
    assert 'sick-001' in body
    assert 'monthly worksheet review' in body
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0


@pytest.mark.parametrize('leave_type', ['sick', 'unpaid'])
def test_api_preview_refuses_leave_later_in_pay_month(app, client, company_user, frozen_today, leave_type):
    company_id, user_id = company_user
    with app.app_context():
        emp_id = _employee(company_id)
        _leave(company_id, emp_id, leave_type, date(2026, 9, 20), date(2026, 9, 25), user_id=user_id)

    response = client.post(
        '/payroll/api/preview',
        data={'file': (io.BytesIO(CSV), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert response.status_code == 400
    message = response.get_json()['error']
    assert f'approved {leave_type} leave' in message
    assert 'SICK-001' in message
    assert 'monthly worksheet review' in message
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0


@pytest.mark.parametrize('leave_type', ['sick', 'unpaid'])
def test_api_validate_refuses_leave_later_in_pay_month(app, client, company_user, frozen_today, leave_type):
    company_id, user_id = company_user
    with app.app_context():
        emp_id = _employee(company_id)

    preview = client.post(
        '/payroll/api/preview',
        data={'file': (io.BytesIO(CSV), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert preview.status_code == 200
    token = preview.get_json()['preview_token']

    with app.app_context():
        _leave(company_id, emp_id, leave_type, date(2026, 9, 20), date(2026, 9, 25), user_id=user_id)

    validated = client.post('/payroll/api/validate', data={'preview_token': token})
    assert validated.status_code == 400
    message = validated.get_json()['error']
    assert f'approved {leave_type} leave' in message
    assert 'SICK-001' in message
    assert 'monthly worksheet review' in message
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0


@pytest.mark.parametrize('leave_type', ['sick', 'unpaid'])
def test_approval_guard_refuses_late_leave_dated_after_run_date(app, client, company_user, frozen_today, leave_type):
    company_id, user_id = company_user
    with app.app_context():
        emp_id = _employee(company_id)

    uploaded = client.post(
        '/payroll',
        data={'file': (io.BytesIO(CSV), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert uploaded.status_code == 200
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=company_id).one()
        run_id = run.id
        run_date = run.run_date
        assert run_date == FROZEN_TODAY
        approved_at = datetime.now(UTC).replace(tzinfo=None)
        _leave(
            company_id,
            emp_id,
            leave_type,
            date(2026, 9, 20),
            date(2026, 9, 25),
            approved_at=approved_at,
            user_id=user_id,
        )

    refused = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers=JSON_HEADERS,
    )
    assert refused.status_code == 409
    payload = refused.get_json()
    assert payload['ok'] is False
    assert payload.get('rejected') is True
    assert f'approved {leave_type} leave' in payload['message']
    assert 'SICK-001' in payload['message']
    assert payload.get('worksheet_url') == '/payroll/spreadsheet'

    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'rejected'
        assert Payslip.query.filter_by(payroll_run_id=run_id, company_id=company_id).count() == 0

    reloaded = client.get(f'/payroll/{run_id}/confirm')
    html = reloaded.get_data(as_text=True)
    assert 'id="approve-form"' not in html
    assert 'id="approval-rejected-banner"' in html
    assert 'id="approval-worksheet-link"' in html
    assert 'href="/payroll/spreadsheet"' in html
    assert f'approved {leave_type} leave' in html.lower()
    assert 'sick-001' in html.lower()
    assert 'upload the payroll again' not in html.lower()


def test_use_last_payroll_run_refuses_approved_sick_leave_at_approval(app, client, company_user, frozen_today):
    """Use Last Payroll drafts have no tax_breakdown; the approval guard must still catch late sick leave."""
    company_id, user_id = company_user
    with app.app_context():
        emp_id = _employee(company_id)
        last_run = PayrollRun(company_id=company_id, run_date=date(2026, 8, 15), status='completed')
        db.session.add(last_run)
        db.session.flush()
        last_run.generate_reference()
        db.session.add(
            PayrollDraft(
                company_id=company_id,
                payroll_run_id=last_run.id,
                employee_data=[
                    {'id': 'SICK-001', 'name': 'Synthetic Sick Leave Person', 'basic': 9000, 'allowances': 0}
                ],
            )
        )
        db.session.commit()

    last = client.get('/payroll/api/last-run')
    assert last.status_code == 200
    token = last.get_json()['preview_token']

    validated = client.post('/payroll/api/validate', data={'preview_token': token})
    assert validated.status_code == 200
    run_id = validated.get_json()['run_id']
    with app.app_context():
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run_id).one()
        assert not any('tax_breakdown' in row for row in draft.employee_data)
        approved_at = datetime.now(UTC).replace(tzinfo=None)
        _leave(
            company_id,
            emp_id,
            'sick',
            date(2026, 9, 1),
            date(2026, 9, 10),
            approved_at=approved_at,
            user_id=user_id,
        )

    refused = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers=JSON_HEADERS,
    )
    assert refused.status_code == 409
    payload = refused.get_json()
    assert payload.get('rejected') is True
    assert 'approved sick leave' in payload['message']
    assert 'monthly worksheet review' in payload['message']
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'rejected'
        assert Payslip.query.filter_by(payroll_run_id=run_id, company_id=company_id).count() == 0

    reloaded = client.get(f'/payroll/{run_id}/confirm')
    html = reloaded.get_data(as_text=True)
    assert 'id="approve-form"' not in html
    assert 'approved sick leave' in html.lower()
    assert 'id="approval-worksheet-link"' in html


def test_late_leave_json_refusal_and_reloaded_page_without_approve_form(app, client, company_user, frozen_today):
    company_id, user_id = company_user
    with app.app_context():
        emp_id = _employee(company_id)

    uploaded = client.post(
        '/payroll',
        data={'file': (io.BytesIO(CSV), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert uploaded.status_code == 200
    with app.app_context():
        run_id = PayrollRun.query.filter_by(company_id=company_id).one().id
        approved_at = datetime.now(UTC).replace(tzinfo=None)
        _leave(
            company_id, emp_id, 'sick', date(2026, 9, 20), date(2026, 9, 25), approved_at=approved_at, user_id=user_id
        )

    json_refusal = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers=JSON_HEADERS,
    )
    assert json_refusal.status_code == 409
    payload = json_refusal.get_json()
    assert payload['ok'] is False
    assert payload['outcome'] == 'failed'
    assert payload['rejected'] is True
    assert payload['worksheet_url'] == '/payroll/spreadsheet'
    assert 'monthly worksheet review' in payload['message']

    # A plain (non-JSON) refusal redirects to the confirm page, which must show
    # the rejected outcome with the leave reason and worksheet link, no form.
    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        run.status = 'review'
        db.session.commit()

    html_refusal = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        follow_redirects=True,
    )
    html = html_refusal.get_data(as_text=True)
    assert 'id="approve-form"' not in html
    assert 'id="approval-rejected-banner"' in html
    assert 'id="approval-worksheet-link"' in html
    assert 'href="/payroll/spreadsheet"' in html
    assert 'approved sick leave' in html.lower()
    assert 'upload the payroll again' not in html.lower()


def test_eligibility_rejection_keeps_existing_wording_and_upload_link(app, client, company_user, frozen_today):
    company_id, _user_id = company_user
    with app.app_context():
        _employee(company_id)

    uploaded = client.post(
        '/payroll',
        data={'file': (io.BytesIO(CSV), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert uploaded.status_code == 200
    with app.app_context():
        run_id = PayrollRun.query.filter_by(company_id=company_id).one().id

    json_refusal = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        headers=JSON_HEADERS,
    )
    assert json_refusal.status_code == 200
    assert json_refusal.get_json()['ok'] is True

    # Simulate the existing eligibility rejection status (no leave audit row).
    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        run.status = 'rejected'
        db.session.commit()

    page = client.get(f'/payroll/{run_id}/confirm')
    html = page.get_data(as_text=True)
    assert 'id="approve-form"' not in html
    assert 'id="approval-rejected-banner"' in html
    assert 'id="approval-upload-link"' in html
    assert 'no longer eligible' in html.lower()
    assert 'upload the payroll again' in html.lower()
    assert 'id="approval-worksheet-link"' not in html


# ── Rolling 12-month window pins ──────────────────────────────────────────────
# These two tests pin the rolling 12-month window counted back from the pay
# period end (not from the first day of sickness), with the issue #201
# conventions unchanged: 30-day month, daily rate (basic + allowances) / 30,
# days 1-30 full pay, 31-90 half pay, 91+ no pay. Do not change the window or
# the daily rate when adjusting other behaviour.


def test_rolling_window_60_days_from_2025_01_10_plus_jan_2026(app, company_user):
    """Salary 9,000 -> daily 300; 38 in-window old days + 10 half days = 1,500.00."""
    company_id, user_id = company_user
    with app.app_context():
        emp_id = _employee(company_id)
        _leave(company_id, emp_id, 'sick', date(2025, 1, 10), date(2025, 3, 10), user_id=user_id)  # 60 days
        _leave(company_id, emp_id, 'sick', date(2026, 1, 15), date(2026, 1, 24), user_id=user_id)  # 10 days
    assert _worksheet_reduction(company_id, date(2026, 1, 1)) == Decimal('1500.00')


def test_rolling_window_30_days_from_2025_01_15_plus_jan_2026(app, company_user):
    """Salary 9,000 -> daily 300; 13 in-window old days + 5 full-pay days = 0.00."""
    company_id, user_id = company_user
    with app.app_context():
        emp_id = _employee(company_id)
        _leave(company_id, emp_id, 'sick', date(2025, 1, 15), date(2025, 2, 13), user_id=user_id)  # 30 days
        _leave(company_id, emp_id, 'sick', date(2026, 1, 5), date(2026, 1, 9), user_id=user_id)  # 5 days
    assert _worksheet_reduction(company_id, date(2026, 1, 1)) == Decimal('0.00')
