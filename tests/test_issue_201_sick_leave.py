"""Issue #201: one shared sick-leave count, upload refusal and late-leave approval guard.

All companies, employees, credentials and amounts here are synthetic.
"""

import io
import os
import sys
from datetime import UTC, date, timedelta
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
    PayrollRun,
    Payslip,
    TaxRule,
    TenantQuery,
    User,
    UserCompany,
)
from payroll_engine.payroll import calculate_payroll
from payroll_engine.services.payroll_service import process_payroll
from payroll_engine.services.worksheet_review import calculate_rows, create_review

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
                version_name='issue-201-synthetic-rule',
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
        company = Company(name='Issue 201 Synthetic PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='issue201-owner@example.invalid', role='owner')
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


def _employee(company_id, employee_id='SICK-001', basic='9000', allowances='0'):
    employee = Employee(
        company_id=company_id,
        employee_id=employee_id,
        name='Synthetic Sick Leave Person',
        start_date=date(2020, 1, 1),
        basic_salary=Decimal(basic),
        allowances=Decimal(allowances),
        employee_type='monthly',
        tin='1234567890',
        bank_or_telebirr='cbe:1000123456789',
    )
    db.session.add(employee)
    db.session.commit()
    return employee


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
    return leave


def _worksheet_row(company_id, start, employee_id='SICK-001'):
    rows = calculate_rows(company_id, start)
    row = next(row for row in rows if row['id'] == employee_id)
    for key in ('sick_leave_reduction', 'unpaid_leave_reduction', 'tax', 'pension_employee', 'net'):
        row[key] = Decimal(str(row[key]))
    return row


@pytest.mark.parametrize(
    'month_start,expected_reduction',
    [
        (date(2026, 8, 1), Decimal('150.00')),
        (date(2026, 9, 1), Decimal('4500.00')),
        (date(2026, 10, 1), Decimal('4950.00')),
        (date(2026, 11, 1), Decimal('8400.00')),
    ],
)
def test_case_one_continuous_sick_leave_counts_tiers_once(app, company_user, month_start, expected_reduction):
    """9,000 salary, one approved sick leave 1 Aug - 28 Nov: 150, 4500, 4950, 8400."""
    company_id, user_id = company_user
    with app.app_context():
        emp = _employee(company_id)
        _leave(company_id, emp.id, 'sick', date(2026, 8, 1), date(2026, 11, 28), user_id=user_id)
        # Dates after the pay period end and older than 12 months must never count.
        _leave(company_id, emp.id, 'sick', date(2026, 12, 1), date(2026, 12, 10), user_id=user_id)
        _leave(company_id, emp.id, 'sick', date(2025, 7, 1), date(2025, 7, 10), user_id=user_id)
        db.session.commit()

        row = _worksheet_row(company_id, month_start)
        assert row['sick_leave_reduction'] == expected_reduction
        base = calculate_payroll(Decimal('9000'), Decimal('0'))
        assert row['tax'] == base['tax']
        assert row['pension_employee'] == base['pension_employee']
        assert row['net'] == max(Decimal('0.00'), base['net'] - expected_reduction)


def test_case_one_reversed_record_order_gives_same_amounts(app, company_user):
    """Splitting the same 120 days into four leaves entered in reverse order changes nothing."""
    company_id, user_id = company_user
    with app.app_context():
        emp = _employee(company_id)
        chunks = [
            (date(2026, 8, 1), date(2026, 8, 31)),
            (date(2026, 9, 1), date(2026, 9, 30)),
            (date(2026, 10, 1), date(2026, 10, 31)),
            (date(2026, 11, 1), date(2026, 11, 28)),
        ]
        for start, end in reversed(chunks):
            _leave(company_id, emp.id, 'sick', start, end, user_id=user_id)
        db.session.commit()

        expected = {
            date(2026, 8, 1): Decimal('150.00'),
            date(2026, 9, 1): Decimal('4500.00'),
            date(2026, 10, 1): Decimal('4950.00'),
            date(2026, 11, 1): Decimal('8400.00'),
        }
        for month_start, amount in expected.items():
            assert _worksheet_row(company_id, month_start)['sick_leave_reduction'] == amount


@pytest.mark.parametrize('reverse_order', [False, True])
def test_case_two_separate_leaves_share_one_sick_count(app, company_user, reverse_order):
    """20 days in August plus 10 + 10 in September gives 1,500 in September, not 3,000."""
    company_id, user_id = company_user
    with app.app_context():
        emp = _employee(company_id)
        leaves = [
            (date(2026, 8, 1), date(2026, 8, 20)),
            (date(2026, 9, 1), date(2026, 9, 10)),
            (date(2026, 9, 11), date(2026, 9, 20)),
        ]
        for start, end in reversed(leaves) if reverse_order else leaves:
            _leave(company_id, emp.id, 'sick', start, end, user_id=user_id)
        db.session.commit()

        assert _worksheet_row(company_id, date(2026, 8, 1))['sick_leave_reduction'] == Decimal('0.00')
        assert _worksheet_row(company_id, date(2026, 9, 1))['sick_leave_reduction'] == Decimal('1500.00')


def test_first_30_sick_days_deduct_nothing(app, company_user):
    company_id, user_id = company_user
    with app.app_context():
        emp = _employee(company_id)
        _leave(company_id, emp.id, 'sick', date(2026, 8, 1), date(2026, 8, 30), user_id=user_id)
        db.session.commit()
        assert _worksheet_row(company_id, date(2026, 8, 1))['sick_leave_reduction'] == Decimal('0.00')
        _leave(company_id, emp.id, 'sick', date(2026, 8, 31), date(2026, 8, 31), user_id=user_id)
        db.session.commit()
        assert _worksheet_row(company_id, date(2026, 8, 1))['sick_leave_reduction'] == Decimal('150.00')


def test_overlapping_sick_records_count_each_date_once(app, company_user):
    company_id, user_id = company_user
    with app.app_context():
        emp = _employee(company_id)
        _leave(company_id, emp.id, 'sick', date(2026, 8, 1), date(2026, 8, 20), user_id=user_id)
        _leave(company_id, emp.id, 'sick', date(2026, 8, 10), date(2026, 9, 10), user_id=user_id)
        db.session.commit()
        # Distinct sick dates: 1 Aug - 10 Sep = 41 days; 1-10 Sep are days 32-41 (half pay).
        assert _worksheet_row(company_id, date(2026, 9, 1))['sick_leave_reduction'] == Decimal('1500.00')


def test_approval_path_uses_shared_count_and_never_counts_future_sick_days(app, company_user):
    company_id, user_id = company_user
    with app.app_context():
        emp = _employee(company_id)
        _leave(company_id, emp.id, 'sick', date(2026, 8, 1), date(2026, 11, 28), user_id=user_id)
        _leave(company_id, emp.id, 'sick', date(2026, 12, 1), date(2026, 12, 10), user_id=user_id)
        db.session.commit()

        run_date = date(2026, 10, 31)
        calc = calculate_payroll(Decimal('9000'), Decimal('0'))
        run = PayrollRun(company_id=company_id, run_date=run_date, status='review')
        db.session.add(run)
        db.session.flush()
        draft_data = [
            {
                'id': emp.employee_id,
                'name': emp.name,
                'basic': '9000',
                'allowances': '0',
                'gross': str(calc['gross']),
                'tax': str(calc['tax']),
                'pension_employee': str(calc['pension_employee']),
                'pension_employer': str(calc['pension_employer']),
                'net': str(calc['net']),
            }
        ]
        db.session.add(PayrollDraft(company_id=company_id, payroll_run_id=run.id, employee_data=draft_data))
        db.session.commit()

        result = process_payroll(
            run=run,
            company_id=company_id,
            user_id=user_id,
            user_email='issue201-owner@example.invalid',
            request_ip='127.0.0.1',
        )
        assert result.success is True
        payslip = Payslip.query.filter_by(payroll_run_id=run.id, company_id=company_id).one()
        assert payslip.sick_leave_reduction == Decimal('4950.00')
        assert payslip.net_pay == calc['net'] - Decimal('4950.00')


def test_upload_with_approved_sick_leave_is_refused_and_creates_no_draft(app, client, company_user, frozen_today):
    company_id, user_id = company_user
    with app.app_context():
        emp = _employee(company_id)
        _leave(company_id, emp.id, 'sick', date(2026, 9, 1), date(2026, 9, 5), user_id=user_id)
        db.session.commit()

    csv_content = 'employee_id,name,basic_salary,allowances,tin,bank_or_telebirr\nSICK-001,Synthetic Sick Leave Person,9000,0,1234567890,cbe:1000123456789\n'
    response = client.post(
        '/payroll',
        data={'file': (io.BytesIO(csv_content.encode('utf-8')), 'synthetic.csv')},
        content_type='multipart/form-data',
        follow_redirects=True,
    )
    body = response.get_data(as_text=True).lower()
    assert 'approved sick leave' in body
    assert 'sick-001' in body
    assert 'monthly worksheet review' in body
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0
        assert PayrollDraft.query.filter_by(company_id=company_id).count() == 0


def test_api_preview_with_approved_sick_leave_is_refused(app, client, company_user, frozen_today):
    company_id, user_id = company_user
    with app.app_context():
        emp = _employee(company_id)
        _leave(company_id, emp.id, 'sick', date(2026, 9, 1), date(2026, 9, 5), user_id=user_id)
        db.session.commit()

    csv_content = 'employee_id,name,basic_salary,allowances,tin,bank_or_telebirr\nSICK-001,Synthetic Sick Leave Person,9000,0,1234567890,cbe:1000123456789\n'
    response = client.post(
        '/payroll/api/preview',
        data={'file': (io.BytesIO(csv_content.encode('utf-8')), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert response.status_code == 400
    payload = response.get_json()
    assert 'approved sick leave' in payload['error']
    assert 'SICK-001' in payload['error']
    assert 'monthly worksheet review' in payload['error']


@pytest.mark.parametrize(
    'leave_type,start,end,expected_reduction',
    [
        ('sick', date(2026, 8, 1), date(2026, 9, 10), Decimal('1500.00')),
        ('unpaid', date(2026, 9, 1), date(2026, 9, 5), Decimal('1500.00')),
    ],
)
def test_leave_approved_after_upload_refuses_approval_and_unblocks_worksheet(
    app, client, company_user, frozen_today, leave_type, start, end, expected_reduction
):
    company_id, user_id = company_user
    with app.app_context():
        _employee(company_id)

    csv_content = 'employee_id,name,basic_salary,allowances,tin,bank_or_telebirr\nSICK-001,Synthetic Sick Leave Person,9000,0,1234567890,cbe:1000123456789\n'
    uploaded = client.post(
        '/payroll',
        data={'file': (io.BytesIO(csv_content.encode('utf-8')), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert uploaded.status_code == 200
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=company_id).one()
        assert run.status == 'review'
        run_id = run.id
        created_at = run.created_at
        approved_at = (created_at + timedelta(seconds=5)).replace(tzinfo=UTC)
        emp = Employee.query.filter_by(company_id=company_id, employee_id='SICK-001').one()
        _leave(company_id, emp.id, leave_type, start, end, approved_at=approved_at, user_id=user_id)
        db.session.commit()

    refused = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        follow_redirects=True,
    )
    body = refused.get_data(as_text=True).lower()
    assert f'approved {leave_type} leave' in body
    assert 'sick-001' in body
    assert 'monthly worksheet review' in body

    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        assert run.status == 'rejected'
        assert Payslip.query.filter_by(payroll_run_id=run_id, company_id=company_id).count() == 0

        worksheet_run = create_review(company_id, user_id, date(2026, 9, 1))
        assert worksheet_run.id != run_id
        assert worksheet_run.source == 'spreadsheet'
        assert worksheet_run.status == 'review'
        row = _worksheet_row(company_id, date(2026, 9, 1))
        key = 'sick_leave_reduction' if leave_type == 'sick' else 'unpaid_leave_reduction'
        assert row[key] == expected_reduction
