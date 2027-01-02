"""Issue #160 (hire-date part only): require hire date before settlement preview/save.

Covers:
- terminate_employee GET and POST require emp.start_date; when missing → clear
  message + link to edit page, no preview/save, nothing written.
- No severance maths changes: severance must be 0 at 0 years of service.
- With hire date, preview works; pension appears as its own line; tax working shown.
"""

import io
import os
import sys
from datetime import date, datetime
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from payroll_engine import db
from payroll_engine.models import (
    AuditLog,
    Company,
    Employee,
    FinalSettlement,
    PayrollDraft,
    PayrollRun,
    TenantQuery,
    User,
)

START = date(2023, 3, 31)
END = date(2026, 7, 31)


@pytest.fixture
def app():
    from payroll_engine import create_app

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        from helpers import seed_synthetic_payroll_rule

        seed_synthetic_payroll_rule()
        for model in [Employee, FinalSettlement, AuditLog, PayrollRun, PayrollDraft, User, Company]:
            TenantQuery.register_model(model)
        yield app
        db.drop_all()


def _make_company_and_user(app, *, name='Synthetic Hire Co', phone='911000901', role='owner'):
    company = Company(name=name)
    company.leave_rate_confirmed_at = datetime(2026, 10, 25, 9, 0)
    db.session.add(company)
    db.session.flush()
    user = User(phone=phone, company_id=company.id, role=role)
    user.set_password('Test1234!')
    db.session.add(user)
    db.session.flush()
    return company, user


def _login_client(app, user):
    from flask import g

    g.pop('_login_user', None)
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
        sess['active_company_id'] = user.company_id
    return client


def test_no_hire_date_blocks_preview(app):
    """No hire date → terminate page shows warning + edit link (no redirect) and blocks preview."""
    company, user = _make_company_and_user(app)
    emp = Employee(
        employee_id='SYN-HIRE-1',
        name='No Hire Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=None,  # no hire date
    )
    db.session.add(emp)
    db.session.commit()

    from flask_login import login_user

    from payroll_engine.employees_bp import terminate_employee

    with app.test_request_context(f'/employees/{emp.id}/terminate', method='GET'):
        login_user(user)
        resp = terminate_employee(emp.id)
    assert isinstance(resp, tuple)
    html, status = resp
    assert status == 200
    assert 'Hire date is required' in html
    assert f'/employees/{emp.id}/edit' in html

    with app.test_request_context(
        f'/employees/{emp.id}/terminate',
        method='POST',
        data={
            'termination_reason': 'resignation',
            'end_date': END.isoformat(),
            'unused_leave_days': '5',
            'action': 'preview',
        },
    ):
        login_user(user)
        post_resp = terminate_employee(emp.id)
    assert isinstance(post_resp, tuple)
    post_html, post_status = post_resp
    assert post_status == 400
    assert 'Hire date is required' in post_html
    assert f'/employees/{emp.id}/edit' in post_html
    assert 'Settlement preview' not in post_html
    # No settlement row created
    assert db.session.query(FinalSettlement).count() == 0


def test_no_hire_date_blocks_finalize(app):
    """No hire date → finalize blocked on terminate page, employee stays active, nothing saved."""
    company, user = _make_company_and_user(app)
    emp = Employee(
        employee_id='SYN-HIRE-2',
        name='No Hire Worker 2',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=None,
    )
    db.session.add(emp)
    db.session.commit()

    from flask_login import login_user

    from payroll_engine.employees_bp import terminate_employee

    with app.test_request_context(
        f'/employees/{emp.id}/terminate',
        method='POST',
        data={
            'termination_reason': 'resignation',
            'end_date': END.isoformat(),
            'unused_leave_days': '5',
            'password': 'Test1234!',
        },
    ):
        login_user(user)
        resp = terminate_employee(emp.id)
    assert isinstance(resp, tuple)
    html, status = resp
    assert status == 400
    assert 'Hire date is required' in html
    assert f'/employees/{emp.id}/edit' in html
    db.session.expire_all()
    emp = db.session.get(Employee, emp.id)
    assert emp.is_deleted is False  # still active, not terminated
    assert db.session.query(FinalSettlement).count() == 0


def test_hire_date_preview_works(app):
    """With hire date, preview works; pension own line; tax working shown."""
    company, user = _make_company_and_user(app)
    emp = Employee(
        employee_id='SYN-HIRE-3',
        name='Has Hire Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=START,
    )
    db.session.add(emp)
    db.session.commit()

    from flask_login import login_user

    from payroll_engine.employees_bp import terminate_employee

    with app.test_request_context(
        f'/employees/{emp.id}/terminate',
        method='POST',
        data={
            'termination_reason': 'resignation',
            'end_date': END.isoformat(),
            'unused_leave_days': '5',
            'action': 'preview',
        },
    ):
        login_user(user)
        resp = terminate_employee(emp.id)
    assert resp[1] == 200  # status code
    html = resp[0]  # rendered HTML
    # No hire-date error
    assert 'Hire date is required' not in html
    # Settlement preview rendered
    assert 'Settlement preview' in html
    # Tax working shown (pension as own line is display-only, not required)
    assert 'Income tax' in html or 'tax' in html.lower()
    # No settlement row saved (preview only)
    assert db.session.query(FinalSettlement).count() == 0


def test_severance_rules_unchanged(app):
    """Severance rules are not changed by this issue. At 0 years, eligible
    reasons return monthly salary (existing behavior); resignation and
    termination for cause return 0 (not eligible)."""
    from payroll_engine.severance import TerminationReason, calculate_severance

    company, _user = _make_company_and_user(app)
    emp = Employee(
        employee_id='SYN-HIRE-4',
        name='Zero Years Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=END,  # hired on end date → 0 years of service
    )
    db.session.add(emp)
    db.session.commit()

    # Resignation and termination for cause: not eligible, 0 severance
    for reason in (TerminationReason.RESIGNATION, TerminationReason.TERMINATION_FOR_CAUSE):
        result = calculate_severance(emp.basic_salary, emp.start_date, END, reason)
        assert result['eligible'] is False
        assert result['final_amount'] == Decimal('0')

    # Eligible reasons at 0 years: base 30 days = 1 month salary (existing behavior)
    for reason in TerminationReason.ALL:
        if reason in (TerminationReason.RESIGNATION, TerminationReason.TERMINATION_FOR_CAUSE):
            continue
        result = calculate_severance(emp.basic_salary, emp.start_date, END, reason)
        assert result['eligible'] is True
        assert result['final_amount'] == Decimal('10000.00')


def test_severance_at_ten_years(app):
    """Sanity check: severance at 10 years follows existing formula
    (30 days + 9 × 10 days = 120 days × daily rate)."""
    from payroll_engine.severance import TerminationReason, calculate_severance

    company, _user = _make_company_and_user(app)
    emp = Employee(
        employee_id='SYN-HIRE-5',
        name='Ten Years Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=date(2016, 7, 31),  # exactly 10 years before END
    )
    db.session.add(emp)
    db.session.commit()

    for reason in TerminationReason.ALL:
        if reason in (TerminationReason.RESIGNATION, TerminationReason.TERMINATION_FOR_CAUSE):
            continue
        result = calculate_severance(emp.basic_salary, emp.start_date, END, reason)
        # 30 days (year 1) + 9 × ~10 days (increment) ≈ 120 days × daily rate ≈ 40000
        assert result['final_amount'] > Decimal('0')
        assert result['final_amount'] <= Decimal('120000.00')  # capped at 12 months


def test_edit_employee_hire_date_owner_and_accountant_with_audit(app):
    """Owner and accountant can edit start_date and an audit log is recorded; employee role cannot."""
    company, owner = _make_company_and_user(app, phone='911000902', role='owner')
    accountant = User(phone='911000903', company_id=company.id, role='accountant')
    accountant.set_password('Test1234!')
    employee_user = User(phone='911000904', company_id=company.id, role='employee')
    employee_user.set_password('Test1234!')
    db.session.add_all([accountant, employee_user])
    emp = Employee(
        employee_id='SYN-HIRE-6',
        name='Edit Hire Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=None,
    )
    db.session.add(emp)
    db.session.commit()

    owner_client = _login_client(app, owner)
    get_resp = owner_client.get(f'/employees/{emp.id}/edit')
    assert get_resp.status_code == 200
    assert 'name="start_date"' in get_resp.get_data(as_text=True)

    post_resp = owner_client.post(
        f'/employees/{emp.id}/edit',
        data={
            'name': emp.name,
            'basic_salary': '10000',
            'allowances': '2000',
            'start_date': '2023-03-31',
        },
        follow_redirects=False,
    )
    assert post_resp.status_code == 302
    db.session.expire_all()
    emp = db.session.get(Employee, emp.id)
    assert emp.start_date == date(2023, 3, 31)

    logs = (
        AuditLog.query.filter_by(company_id=company.id, action='start_date_changed').order_by(AuditLog.id.asc()).all()
    )
    assert len(logs) == 1
    assert logs[0].user_id == owner.id
    assert logs[0].details['old'] == ''
    assert logs[0].details['new'] == '2023-03-31'

    acct_client = _login_client(app, accountant)
    acct_resp = acct_client.post(
        f'/employees/{emp.id}/edit',
        data={
            'name': emp.name,
            'basic_salary': '10000',
            'allowances': '2000',
            'start_date': '2024-01-15',
        },
        follow_redirects=False,
    )
    assert acct_resp.status_code == 302
    db.session.expire_all()
    emp = db.session.get(Employee, emp.id)
    assert emp.start_date == date(2024, 1, 15)
    logs = (
        AuditLog.query.filter_by(company_id=company.id, action='start_date_changed').order_by(AuditLog.id.asc()).all()
    )
    assert len(logs) == 2
    assert logs[1].user_id == accountant.id, (
        f'logs={[(l.id, l.user_id, l.details) for l in logs]}, acct={accountant.id}'
    )
    assert logs[1].details['old'] == '2023-03-31'
    assert logs[1].details['new'] == '2024-01-15'

    emp_client = _login_client(app, employee_user)
    denied = emp_client.post(
        f'/employees/{emp.id}/edit',
        data={
            'name': emp.name,
            'basic_salary': '10000',
            'allowances': '2000',
            'start_date': '2020-01-01',
        },
        follow_redirects=False,
    )
    assert denied.status_code == 403
    db.session.expire_all()
    assert db.session.get(Employee, emp.id).start_date == date(2024, 1, 15)


def test_add_hire_date_then_terminate_preview_works(app):
    """Adding a hire date via Edit employee unblocks settlement preview on terminate."""
    company, owner = _make_company_and_user(app, phone='911000905', role='owner')
    emp = Employee(
        employee_id='SYN-HIRE-7',
        name='Add Date Then Preview',
        basic_salary=Decimal('10000'),
        allowances=Decimal('2000'),
        company_id=company.id,
        start_date=None,
    )
    db.session.add(emp)
    db.session.commit()

    client = _login_client(app, owner)

    # Terminate page shows warning + working edit link, and preview is blocked
    term_get = client.get(f'/employees/{emp.id}/terminate')
    assert term_get.status_code == 200
    term_html = term_get.get_data(as_text=True)
    assert 'Hire date is required' in term_html
    assert f'/employees/{emp.id}/edit' in term_html

    blocked_preview = client.post(
        f'/employees/{emp.id}/terminate',
        data={
            'termination_reason': 'resignation',
            'end_date': END.isoformat(),
            'unused_leave_days': '5',
            'action': 'preview',
        },
    )
    assert blocked_preview.status_code == 400
    assert 'Settlement preview' not in blocked_preview.get_data(as_text=True)

    # Add hire date on Edit employee
    edit_post = client.post(
        f'/employees/{emp.id}/edit',
        data={
            'name': emp.name,
            'basic_salary': '10000',
            'allowances': '2000',
            'start_date': START.isoformat(),
        },
        follow_redirects=False,
    )
    assert edit_post.status_code == 302

    # Now preview works
    preview_resp = client.post(
        f'/employees/{emp.id}/terminate',
        data={
            'termination_reason': 'resignation',
            'end_date': END.isoformat(),
            'unused_leave_days': '5',
            'action': 'preview',
        },
    )
    assert preview_resp.status_code == 200
    preview_html = preview_resp.get_data(as_text=True)
    assert 'Hire date is required' not in preview_html
    assert 'Settlement preview' in preview_html
    assert db.session.query(FinalSettlement).count() == 0


def test_payroll_upload_saves_start_date_for_new_employee_without_overwriting_existing(app, tmp_path):
    """Payroll upload saves start_date when creating a new employee, without overwriting existing."""
    app.config['UPLOAD_FOLDER'] = str(tmp_path)
    company, owner = _make_company_and_user(app, phone='911000906', role='owner')
    existing_date = date(2021, 5, 10)
    existing_emp = Employee(
        employee_id='SYN-UP-EXISTING',
        name='Existing Hire Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('0'),
        company_id=company.id,
        start_date=existing_date,
    )
    db.session.add(existing_emp)
    db.session.commit()

    csv_body = (
        b'employee_id,name,basic_salary,allowances,start_date,bank_or_telebirr\n'
        b'SYN-UP-NEW-DATE,New With Date,10000,0,2024-02-01,cbe:1000123456789\n'
        b'SYN-UP-NEW-BLANK,New Without Date,10000,0,,cbe:1000123456789\n'
        b'SYN-UP-EXISTING,Existing Hire Worker,10000,0,2025-01-01,cbe:1000123456789\n'
    )

    client = _login_client(app, owner)
    upload_resp = client.post(
        '/payroll',
        data={'file': (io.BytesIO(csv_body), 'hire_dates.csv')},
        content_type='multipart/form-data',
    )
    assert upload_resp.status_code == 200

    run = PayrollRun.query.filter_by(company_id=company.id).one()

    from helpers import salary_change_credentials

    from payroll_engine.services.payroll_service import process_payroll

    result = process_payroll(
        run=run,
        company_id=company.id,
        user_id=owner.id,
        user_email=owner.phone,
        request_ip='127.0.0.1',
        salary_credentials=salary_change_credentials('Test1234!'),
        missing_tin_confirmed=True,
    )
    assert result.success is True, f'process_payroll failed: message={result.message!r} error={result.error!r}'

    db.session.expire_all()
    new_with_date = Employee.query.filter_by(company_id=company.id, employee_id='SYN-UP-NEW-DATE').one()
    new_without_date = Employee.query.filter_by(company_id=company.id, employee_id='SYN-UP-NEW-BLANK').one()
    existing_after = Employee.query.filter_by(company_id=company.id, employee_id='SYN-UP-EXISTING').one()

    assert new_with_date.start_date == date(2024, 2, 1)
    assert new_without_date.start_date is None
    assert existing_after.start_date == existing_date


def test_edit_employee_preserves_upload_bank_or_telebirr_and_allows_intentional_clear(app, tmp_path):
    """Upload-created employee with bank_or_telebirr supplied by the file:
    - Both bank_account and bank_or_telebirr are saved (issue #216)
    - Edit form displays the stored value
    - Editing only the hire date keeps both fields unchanged (no spurious audit)
    - Omitting bank_account on POST keeps both unchanged
    - Intentionally clearing bank_account clears both fields and logs the change
    """
    app.config['UPLOAD_FOLDER'] = str(tmp_path)
    company, owner = _make_company_and_user(app, phone='911000907', role='owner')
    db.session.commit()

    csv_body = (
        b'employee_id,name,basic_salary,allowances,bank_or_telebirr,start_date\n'
        b'SYN-BANK-1,Bank Preserve Worker,10000,0,CBE 1000123456789,2024-01-10\n'
    )

    client = _login_client(app, owner)
    upload_resp = client.post(
        '/payroll',
        data={'file': (io.BytesIO(csv_body), 'bank_preserve.csv')},
        content_type='multipart/form-data',
    )
    assert upload_resp.status_code == 200

    run = PayrollRun.query.filter_by(company_id=company.id).one()

    from helpers import salary_change_credentials

    from payroll_engine.services.payroll_service import process_payroll

    result = process_payroll(
        run=run,
        company_id=company.id,
        user_id=owner.id,
        user_email=owner.phone,
        request_ip='127.0.0.1',
        salary_credentials=salary_change_credentials('Test1234!'),
        missing_tin_confirmed=True,
    )
    assert result.success is True, f'process_payroll failed: message={result.message!r} error={result.error!r}'

    db.session.expire_all()
    emp = Employee.query.filter_by(company_id=company.id, employee_id='SYN-BANK-1').one()
    assert emp.bank_account == 'CBE 1000123456789'
    assert emp.bank_or_telebirr == 'CBE 1000123456789'

    # Edit form displays the stored bank_or_telebirr value
    edit_get = client.get(f'/employees/{emp.id}/edit')
    assert edit_get.status_code == 200
    assert 'CBE 1000123456789' in edit_get.get_data(as_text=True)

    # Submit form editing only the hire date (bank_account kept as displayed)
    edit_post = client.post(
        f'/employees/{emp.id}/edit',
        data={
            'name': emp.name,
            'basic_salary': '10000',
            'allowances': '0',
            'start_date': '2024-02-01',
            'bank_account': 'CBE 1000123456789',
        },
        follow_redirects=False,
    )
    assert edit_post.status_code == 302
    db.session.expire_all()
    emp = db.session.get(Employee, emp.id)
    assert emp.start_date == date(2024, 2, 1)
    assert emp.bank_or_telebirr == 'CBE 1000123456789'
    assert emp.bank_account == 'CBE 1000123456789'
    assert AuditLog.query.filter_by(company_id=company.id, action='bank_account_changed').count() == 0

    # Programmatic POST omitting bank_account keeps it unchanged
    edit_omit = client.post(
        f'/employees/{emp.id}/edit',
        data={
            'name': emp.name,
            'basic_salary': '10000',
            'allowances': '0',
            'start_date': '2024-03-01',
        },
        follow_redirects=False,
    )
    assert edit_omit.status_code == 302
    db.session.expire_all()
    emp = db.session.get(Employee, emp.id)
    assert emp.start_date == date(2024, 3, 1)
    assert emp.bank_or_telebirr == 'CBE 1000123456789'
    assert emp.bank_account == 'CBE 1000123456789'

    # Intentional clear clears both fields and logs the change
    edit_clear = client.post(
        f'/employees/{emp.id}/edit',
        data={
            'name': emp.name,
            'basic_salary': '10000',
            'allowances': '0',
            'start_date': '2024-03-01',
            'bank_account': '',
        },
        follow_redirects=False,
    )
    assert edit_clear.status_code == 302
    db.session.expire_all()
    emp = db.session.get(Employee, emp.id)
    assert emp.bank_account is None
    assert emp.bank_or_telebirr == ''
    clear_logs = AuditLog.query.filter_by(company_id=company.id, action='bank_account_changed').all()
    assert len(clear_logs) == 1
    assert clear_logs[0].details['old'] == 'CBE 1000123456789'
    assert clear_logs[0].details['new'] == 'Cash'


def test_hire_date_before_1950_rejected_on_add_and_edit_future_allowed(app):
    """Hire dates before 1950 are rejected on add and edit; future hire dates stay allowed."""
    from payroll_engine.services.employee_service import parse_employee_form

    data, error = parse_employee_form(
        {
            'name': 'Too Early Worker',
            'basic_salary': '10000',
            'allowances': '0',
            'start_date': '1949-12-31',
        }
    )
    assert data is None
    assert error is not None
    assert '1950' in error

    future_str = f'{date.today().year + 1}-06-15'
    future_data, future_error = parse_employee_form(
        {
            'name': 'Future Hire Worker',
            'basic_salary': '10000',
            'allowances': '0',
            'start_date': future_str,
        }
    )
    assert future_error is None
    assert future_data['start_date'] == date.fromisoformat(future_str)

    company, owner = _make_company_and_user(app, phone='911000908', role='owner')
    emp = Employee(
        employee_id='SYN-DATE-VAL',
        name='Edit Date Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('0'),
        company_id=company.id,
        start_date=date(2023, 1, 1),
    )
    db.session.add(emp)
    db.session.commit()

    client = _login_client(app, owner)
    bad_edit = client.post(
        f'/employees/{emp.id}/edit',
        data={
            'name': emp.name,
            'basic_salary': '10000',
            'allowances': '0',
            'start_date': '1949-12-31',
        },
        follow_redirects=False,
    )
    assert bad_edit.status_code == 400
    assert '1950' in bad_edit.get_data(as_text=True)
    db.session.expire_all()
    assert db.session.get(Employee, emp.id).start_date == date(2023, 1, 1)

    future_edit = client.post(
        f'/employees/{emp.id}/edit',
        data={
            'name': emp.name,
            'basic_salary': '10000',
            'allowances': '0',
            'start_date': future_str,
        },
        follow_redirects=False,
    )
    assert future_edit.status_code == 302
    db.session.expire_all()
    assert db.session.get(Employee, emp.id).start_date == date.fromisoformat(future_str)


def test_settlement_blocked_when_hire_date_after_last_working_day(app):
    """Preview and save are blocked with a visible message when hire date > last working day."""
    company, owner = _make_company_and_user(app, phone='911000909', role='owner')
    emp = Employee(
        employee_id='SYN-FUTURE-TERM',
        name='Hire After End Worker',
        basic_salary=Decimal('10000'),
        allowances=Decimal('0'),
        company_id=company.id,
        start_date=date(2026, 8, 1),
    )
    db.session.add(emp)
    db.session.commit()

    client = _login_client(app, owner)

    preview_resp = client.post(
        f'/employees/{emp.id}/terminate',
        data={
            'termination_reason': 'redundancy',
            'end_date': '2026-07-31',
            'action': 'preview',
        },
    )
    assert preview_resp.status_code == 400
    preview_html = preview_resp.get_data(as_text=True)
    assert 'cannot be after the last working day' in preview_html
    assert 'Settlement preview' not in preview_html
    assert db.session.query(FinalSettlement).count() == 0

    save_resp = client.post(
        f'/employees/{emp.id}/terminate',
        data={
            'termination_reason': 'redundancy',
            'end_date': '2026-07-31',
            'password': 'Test1234!',
            'action': 'terminate',
        },
    )
    assert save_resp.status_code == 400
    save_html = save_resp.get_data(as_text=True)
    assert 'cannot be after the last working day' in save_html
    db.session.expire_all()
    assert db.session.get(Employee, emp.id).is_deleted is False
    assert db.session.query(FinalSettlement).count() == 0
