"""Issue #202: 'Use Last Payroll' must build the preview from current employees.

Regression coverage for GET /payroll/api/last-run:
- offers the active employees eligible for the new pay period, including
  new hires (marked as new), never deleted employees or future hires;
- uses the CURRENT basic pay, allowances and bank account, never the
  previous run's figures (worksheet run or uploaded run alike);
- a locked run counts as the previous payroll;
- refuses — pointing at the monthly worksheet, saving no preview — when a
  fact applies that the simple review cannot include (active deductions,
  approved sick/unpaid leave, daily workers, other pay items);
- validate on the issued token succeeds and approval pays exactly the
  previewed amounts.

All people, companies and amounts in this file are synthetic test data.
"""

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
    EmployeeAllowance,
    EmployeeDeduction,
    Leave,
    PayrollDraft,
    PayrollPreview,
    PayrollRun,
    Payslip,
    TaxRule,
    User,
    UserCompany,
)
from payroll_engine.models_payroll_elements import PayItemType, PayrollItemAssignment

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
FROZEN_TODAY = date(2026, 12, 28)
PERIOD_END = date(2026, 12, 31)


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
        'payroll_engine.validation.date',
    ):
        monkeypatch.setattr(target, _FrozenDate)
    return FROZEN_TODAY


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///:memory:')
    monkeypatch.setenv('UPLOAD_FOLDER', str(tmp_path))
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
                version_name='issue-202-synthetic-rule',
                effective_date=date(1900, 1, 1),
                status='active',
                rules_json=RULES,
            )
        )
        db.session.commit()
        yield application
        db.session.remove()
        db.drop_all()


@pytest.fixture
def company_user(app):
    with app.app_context():
        company = Company(name='Issue 202 Synthetic PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='issue202-owner@example.invalid', role='owner')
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


def _add_employee(
    app,
    company_id,
    employee_id,
    name=None,
    *,
    start_date=None,
    basic='10000',
    allowances='0',
    employee_type='monthly',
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
            employee_type=employee_type,
            tin='1234567890',
            bank_or_telebirr=bank,
        )
        db.session.add(employee)
        db.session.commit()
        return employee.id


def _completed_run(
    app,
    company_id,
    *,
    status='completed',
    source='spreadsheet',
    period='SYN-202-OLD',
    run_date=date(2026, 11, 1),
    draft_rows=None,
    payslips=(),
):
    """Create a previous payroll run with optional payslips and retained draft rows."""
    with app.app_context():
        run = PayrollRun(
            company_id=company_id,
            run_date=run_date,
            status=status,
            source=source,
            period=period,
        )
        db.session.add(run)
        db.session.flush()
        run.generate_reference()
        for employee_pk, gross, net in payslips:
            db.session.add(
                Payslip(
                    company_id=company_id,
                    payroll_run_id=run.id,
                    employee_id=employee_pk,
                    gross_salary=Decimal(gross),
                    tax=Decimal('1000'),
                    employee_pension=Decimal('700'),
                    employer_pension=Decimal('1100'),
                    net_pay=Decimal(net),
                )
            )
        if draft_rows is not None:
            db.session.add(PayrollDraft(company_id=company_id, payroll_run_id=run.id, employee_data=draft_rows))
        db.session.commit()
        return run.id


def _worksheet_draft_row(employee_pk, code, name, basic='10000.00'):
    """A draft row shaped the way the monthly worksheet stores it (strings, bank key)."""
    return {
        'id': code,
        'employee_pk': employee_pk,
        'name': name,
        'basic': basic,
        'allowances': '0.00',
        'bank': 'cbe:1000000000000',
        'tin': '1234567890',
        'department': '',
        'position': '',
        'gross': basic,
        'taxable': '9300.00',
        'tax': '1475.00',
        'pension_employee': '700.00',
        'pension_employer': '1100.00',
        'net': '7825.00',
        'worksheet_period_start': '2026-11-01',
        'line_items': [],
        'balance_movements': [],
    }


# ──────────────────────────────────────────────────────────────────────
# The exact scenario from the issue: October worksheet run, raise, new hire
# ──────────────────────────────────────────────────────────────────────


def test_worksheet_run_current_raise_new_hire_and_validate(app, company_user, frozen_today):
    company_id, user_id = company_user
    e1_pk = _add_employee(
        app, company_id, 'RAISE-1', 'Synthetic Raised Person', start_date=date(2026, 10, 1), basic='10000'
    )
    # October was prepared with the monthly worksheet and approved: the run
    # keeps its worksheet-shaped draft with the OLD amounts as strings.
    _completed_run(
        app,
        company_id,
        source='spreadsheet',
        draft_rows=[_worksheet_draft_row(e1_pk, 'RAISE-1', 'Synthetic Raised Person')],
        payslips=[(e1_pk, '10000', '8300')],
    )
    # Then the raise, a bank change, and a new hire starting 1 November.
    with app.app_context():
        e1 = db.session.get(Employee, e1_pk)
        e1.basic_salary = Decimal('12000')
        e1.bank_or_telebirr = 'telebirr:0911111111'
        db.session.commit()
    _add_employee(app, company_id, 'NEW-2', 'Synthetic November Hire', start_date=date(2026, 11, 1), basic='7000')

    client = _client(app, company_id, user_id)
    response = client.get('/payroll/api/last-run')
    assert response.status_code == 200
    data = response.get_json()
    assert data['ok'] is True

    # Both people are offered; the new hire is flagged as new.
    assert data['employee_count'] == 2
    assert data['new_employee_count'] == 1
    by_id = {row['id']: row for row in data['employees']}
    assert set(by_id) == {'RAISE-1', 'NEW-2'}
    assert by_id['RAISE-1']['is_new'] is False
    assert by_id['NEW-2']['is_new'] is True

    # Current basic pay and bank account — never the old run's 10,000 / old bank.
    assert by_id['RAISE-1']['basic'] == 12000.0
    assert Decimal(str(by_id['RAISE-1']['gross'])) == Decimal('12000.00')
    assert by_id['RAISE-1']['bank_account'] == 'telebirr:0911111111'
    assert by_id['NEW-2']['basic'] == 7000.0
    assert Decimal(str(by_id['NEW-2']['gross'])) == Decimal('7000.00')
    assert by_id['NEW-2']['bank_account'] == 'cbe:1000123456789'

    # No employee is excluded, and future hires stay invisible (covered in
    # detail by the issue #191 tests; here there are none).
    assert data['excluded_employees'] == []

    # Validate succeeds on the single-use token and keeps both people.
    validated = client.post('/payroll/api/validate', data={'preview_token': data['preview_token']})
    assert validated.status_code == 200
    vdata = validated.get_json()
    assert vdata['ok'] is True
    run_id = vdata['run_id']
    with app.app_context():
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run_id).one()
        assert {row['id'] for row in draft.employee_data} == {'RAISE-1', 'NEW-2'}
        assert not any('tax_breakdown' in row for row in draft.employee_data)
        raised = next(row for row in draft.employee_data if row['id'] == 'RAISE-1')
        assert float(raised['basic']) == 12000.0
        assert raised['bank'] == 'telebirr:0911111111'


def test_uploaded_run_current_raise_and_new_hire(app, company_user, frozen_today):
    company_id, user_id = company_user
    e1_pk = _add_employee(
        app, company_id, 'UP-1', 'Synthetic Upload Person', start_date=date(2026, 10, 1), basic='10000'
    )
    # An approved uploaded run: payslips and a retained draft with the old pay.
    _completed_run(
        app,
        company_id,
        source='upload',
        period='SYN-202-UP',
        draft_rows=[{'id': 'UP-1', 'name': 'Synthetic Upload Person', 'basic': 10000, 'allowances': 0}],
        payslips=[(e1_pk, '10000', '8300')],
    )
    with app.app_context():
        e1 = db.session.get(Employee, e1_pk)
        e1.basic_salary = Decimal('12000')
        db.session.commit()
    _add_employee(app, company_id, 'UP-2', 'Synthetic Upload New Hire', start_date=date(2026, 12, 1), basic='7000')

    client = _client(app, company_id, user_id)
    response = client.get('/payroll/api/last-run')
    assert response.status_code == 200
    data = response.get_json()
    assert data['ok'] is True
    by_id = {row['id']: row for row in data['employees']}
    assert set(by_id) == {'UP-1', 'UP-2'}
    assert by_id['UP-1']['is_new'] is False
    assert by_id['UP-1']['basic'] == 12000.0
    assert by_id['UP-2']['is_new'] is True
    assert by_id['UP-2']['basic'] == 7000.0


def test_locked_run_counts_as_previous(app, company_user, frozen_today):
    company_id, user_id = company_user
    e1_pk = _add_employee(app, company_id, 'LOCK-1', 'Synthetic Locked Person', start_date=date(2026, 10, 1))
    run_id = _completed_run(
        app, company_id, status='locked', source='upload', period='SYN-202-LOCK', payslips=[(e1_pk, '10000', '8300')]
    )

    client = _client(app, company_id, user_id)
    response = client.get('/payroll/api/last-run')
    assert response.status_code == 200
    data = response.get_json()
    assert data['ok'] is True
    assert data['employee_count'] == 1
    assert data['employees'][0]['id'] == 'LOCK-1'
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'locked'


def test_deleted_employee_not_offered(app, company_user, frozen_today):
    company_id, user_id = company_user
    stay_pk = _add_employee(app, company_id, 'STAY-1', 'Synthetic Staying Person', start_date=date(2026, 10, 1))
    gone_pk = _add_employee(app, company_id, 'GONE-1', 'Synthetic Deleted Person', start_date=date(2026, 10, 1))
    _completed_run(
        app,
        company_id,
        source='upload',
        period='SYN-202-DEL',
        payslips=[(stay_pk, '10000', '8300'), (gone_pk, '9000', '7500')],
    )
    with app.app_context():
        gone = db.session.get(Employee, gone_pk)
        gone.is_deleted = True
        db.session.commit()

    client = _client(app, company_id, user_id)
    response = client.get('/payroll/api/last-run')
    assert response.status_code == 200
    data = response.get_json()
    assert data['ok'] is True
    assert [row['id'] for row in data['employees']] == ['STAY-1']


# ──────────────────────────────────────────────────────────────────────
# Approval pays exactly what the preview showed
# ──────────────────────────────────────────────────────────────────────


def test_approval_pays_the_previewed_amounts(app, company_user, frozen_today):
    company_id, user_id = company_user
    _add_employee(
        app,
        company_id,
        'PAY-1',
        'Synthetic Raised Allowance Person',
        start_date=date(2026, 10, 1),
        basic='12000',
        allowances='2000',
    )
    _add_employee(app, company_id, 'PAY-2', 'Synthetic New Hire Person', start_date=date(2026, 12, 1), basic='7000')
    # A previous completed run must exist for 'Use Last Payroll'.
    with app.app_context():
        run = PayrollRun(
            company_id=company_id,
            run_date=date(2026, 11, 1),
            status='completed',
            source='upload',
            period='SYN-202-PAY-OLD',
        )
        db.session.add(run)
        db.session.flush()
        run.generate_reference()
        db.session.commit()

    client = _client(app, company_id, user_id)
    response = client.get('/payroll/api/last-run')
    assert response.status_code == 200
    data = response.get_json()
    assert data['ok'] is True
    preview = {row['id']: row for row in data['employees']}
    assert set(preview) == {'PAY-1', 'PAY-2'}

    validated = client.post('/payroll/api/validate', data={'preview_token': data['preview_token']})
    assert validated.status_code == 200
    run_id = validated.get_json()['run_id']

    approved = client.post(
        '/payroll/approve',
        data={'run_id': run_id, 'password': PASSWORD},
        follow_redirects=True,
    )
    assert approved.status_code == 200
    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        assert run.status == 'completed'
        payslips = Payslip.query.filter_by(company_id=company_id, payroll_run_id=run_id).all()
        by_code = {db.session.get(Employee, ps.employee_id).employee_id: ps for ps in payslips}
        assert set(by_code) == {'PAY-1', 'PAY-2'}
        for code, row in preview.items():
            payslip = by_code[code]
            assert payslip.gross_salary == Decimal(str(row['gross'])), code
            assert payslip.tax == Decimal(str(row['tax'])), code
            assert payslip.employee_pension == Decimal(str(row['pension'])), code
            assert payslip.net_pay == Decimal(str(row['net'])), code


# ──────────────────────────────────────────────────────────────────────
# Refusals: facts the simple review cannot include
# ──────────────────────────────────────────────────────────────────────


def _previous_run_with_employee(app, company_id, code='EMP-A', basic='10000'):
    employee_pk = _add_employee(app, company_id, code, f'Synthetic {code}', start_date=date(2026, 10, 1), basic=basic)
    _completed_run(app, company_id, source='upload', period='SYN-202-A', payslips=[(employee_pk, basic, '8300')])
    return employee_pk


def _assert_refused(app, client, company_id, *fragments):
    response = client.get('/payroll/api/last-run')
    assert response.status_code == 400
    data = response.get_json()
    assert data['ok'] is False
    message = data['error']
    assert 'monthly worksheet review' in message
    for fragment in fragments:
        assert fragment in message, message
    with app.app_context():
        assert PayrollPreview.query.filter_by(company_id=company_id).count() == 0


def test_refuses_active_loan_deduction(app, company_user, frozen_today):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    with app.app_context():
        db.session.add(
            EmployeeDeduction(
                company_id=company_id,
                employee_id=employee_pk,
                deduction_type='loan',
                label='Synthetic Staff Loan',
                amount_mode='fixed',
                amount=Decimal('500'),
                tracking_mode='declining',
                total_to_recover=Decimal('6000'),
                remaining_balance=Decimal('6000'),
                start_date=date(2026, 12, 1),
                is_active=True,
            )
        )
        db.session.commit()

    client = _client(app, company_id, user_id)
    _assert_refused(app, client, company_id, 'active deductions', 'EMP-A')


def test_refuses_approved_sick_leave(app, company_user, frozen_today):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    with app.app_context():
        db.session.add(
            Leave(
                company_id=company_id,
                employee_id=employee_pk,
                leave_type='sick',
                start_date=date(2026, 12, 10),
                end_date=date(2026, 12, 15),
                days_requested=6,
                status='approved',
                approved_by=user_id,
                approved_at=datetime.now(UTC).replace(tzinfo=None),
            )
        )
        db.session.commit()

    client = _client(app, company_id, user_id)
    _assert_refused(app, client, company_id, 'approved sick leave', 'EMP-A')


def test_refuses_daily_worker(app, company_user, frozen_today):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    with app.app_context():
        employee = db.session.get(Employee, employee_pk)
        employee.employee_type = 'daily'
        db.session.commit()

    client = _client(app, company_id, user_id)
    _assert_refused(app, client, company_id, 'daily-worker attendance', 'EMP-A')


def test_refuses_other_pay_item_assignment(app, company_user, frozen_today):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    with app.app_context():
        from payroll_engine.catalog import seed_company_catalog

        seed_company_catalog(company_id)
        transport = PayItemType.query.filter_by(company_id=company_id, key='transport').one()
        db.session.add(
            PayrollItemAssignment(
                company_id=company_id,
                employee_id=employee_pk,
                pay_item_type_id=transport.id,
                fixed_amount=Decimal('2000'),
                is_active=True,
            )
        )
        db.session.commit()

    client = _client(app, company_id, user_id)
    _assert_refused(app, client, company_id, 'other pay items', 'EMP-A')


def test_refuses_itemised_allowance_records(app, company_user, frozen_today):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    with app.app_context():
        db.session.add(
            EmployeeAllowance(
                company_id=company_id,
                employee_id=employee_pk,
                allowance_type='transport',
                amount=Decimal('2000'),
                tax_treatment='partial',
            )
        )
        db.session.commit()

    client = _client(app, company_id, user_id)
    _assert_refused(app, client, company_id, 'itemised allowance records', 'EMP-A')


def test_exhausted_deduction_does_not_refuse(app, company_user, frozen_today):
    company_id, user_id = company_user
    employee_pk = _previous_run_with_employee(app, company_id)
    with app.app_context():
        db.session.add(
            EmployeeDeduction(
                company_id=company_id,
                employee_id=employee_pk,
                deduction_type='advance',
                label='Synthetic Exhausted Advance',
                amount_mode='fixed',
                amount=Decimal('500'),
                tracking_mode='declining',
                total_to_recover=Decimal('6000'),
                remaining_balance=Decimal('0'),
                start_date=date(2026, 10, 1),
                is_active=True,
            )
        )
        db.session.commit()

    client = _client(app, company_id, user_id)
    response = client.get('/payroll/api/last-run')
    assert response.status_code == 200
    data = response.get_json()
    assert data['ok'] is True
    assert [row['id'] for row in data['employees']] == ['EMP-A']


def test_no_previous_run_is_404(app, company_user, frozen_today):
    company_id, user_id = company_user
    _add_employee(app, company_id, 'NONE-1', 'Synthetic No Run Person', start_date=date(2026, 10, 1))

    client = _client(app, company_id, user_id)
    response = client.get('/payroll/api/last-run')
    assert response.status_code == 404
    assert response.get_json()['ok'] is False
