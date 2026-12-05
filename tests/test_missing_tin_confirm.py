"""Issue #132: missing TIN warning, explicit bypass confirmation and audit.

These tests exercise the real approval route. A missing TIN must never be a
quiet warning: the confirmation screen names every affected employee, the
approval route refuses an unconfirmed bypass, and a confirmed bypass writes
exactly one frozen audit row.
"""

import io
import os
import sys
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
from uuid import uuid4

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'

from helpers import seed_synthetic_payroll_rule

from payroll_engine import create_app, db
from payroll_engine.models import (
    AuditLog,
    Company,
    Employee,
    PayrollDraft,
    PayrollRun,
    Payslip,
    User,
    UserCompany,
)
from payroll_engine.validation import validate_payroll_data

PASSWORD = 'TestPass1!'
BYPASS_ACTION = 'TIN_MISSING_CONFIRMED'


class Inputs(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.values = {}
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == 'input' and values.get('name'):
            self.values[values['name']] = values.get('value', '')


@pytest.fixture
def app():
    os.environ['FLASK_ENV'] = 'testing'
    app = create_app()
    app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
    )
    with app.app_context():
        db.create_all()
        seed_synthetic_payroll_rule()
        yield app
        db.session.remove()
        db.drop_all()


def _seed_approval(app, tins, *, first_names=None):
    """One owner, one review run, one draft row per employee."""
    with app.app_context():
        company = Company(name='Confirmation Test PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()

        owner = User(email='tin-owner@example.invalid', role='owner', company_id=company.id)
        owner.set_password(PASSWORD)
        db.session.add(owner)
        db.session.flush()
        db.session.add(UserCompany(user_id=owner.id, company_id=company.id, role='owner'))

        employees = []
        rows = []
        for index, tin in enumerate(tins, 1):
            first_name = (first_names or {}).get(index, f'Person{index}')
            employee = Employee(
                company_id=company.id,
                employee_id=f'EMP{index:03d}',
                name=f'{first_name} Test',
                first_name=first_name,
                father_name='',
                grandfather_name='',
                basic_salary=Decimal('10000.00'),
                allowances=Decimal('0.00'),
                bank_or_telebirr=f'SYNTHETIC-BANK-{index:03d}',
                tin=tin or None,
            )
            db.session.add(employee)
            db.session.flush()
            employees.append(employee)
            rows.append(
                {
                    'id': employee.employee_id,
                    'employee_pk': employee.id,
                    'name': employee.name,
                    'basic': 10000,
                    'allowances': 0,
                    'bank': f'SYNTHETIC-BANK-{index:03d}',
                    'tin': tin or '',
                    'gross': 10000,
                    'tax': 1500,
                    'pension_employee': 700,
                    'pension_employer': 1100,
                    'net': 7800,
                }
            )

        run = PayrollRun(
            company_id=company.id,
            run_date=date(2026, 7, 1),
            status='review',
            source='upload',
            reference='PR-TIN-TEST',
        )
        db.session.add(run)
        db.session.flush()
        db.session.add(
            PayrollDraft(
                payroll_run_id=run.id,
                company_id=company.id,
                employee_data=rows,
            )
        )
        db.session.commit()
        return company.id, owner.id, run.id, [employee.employee_id for employee in employees]


def _client(app, company_id, user_id):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id
    return client


def _approval_form(client, run_id):
    response = client.get(f'/payroll/{run_id}/confirm')
    assert response.status_code == 200, response.get_data(as_text=True)
    values = Inputs(response.get_data(as_text=True)).values
    return response, {
        key: values[key]
        for key in ('run_id', 'run_version', 'idempotency_key', 'missing_tin_fingerprint')
        if key in values
    }


def _approve(client, run_id, *, confirm=False):
    response, data = _approval_form(client, run_id)
    data['password'] = PASSWORD
    data.setdefault('idempotency_key', str(uuid4()))
    if confirm:
        data['missing_tin_confirmed'] = 'yes'
    return response, data, client.post('/payroll/approve', data=data, follow_redirects=True)


def _bypass_logs(company_id):
    return AuditLog.query.filter_by(company_id=company_id, action=BYPASS_ACTION).all()


def test_missing_tin_warning_names_employee_and_requires_confirmation(app):
    company_id, user_id, run_id, _ = _seed_approval(app, ['TIN-001', ''])
    client = _client(app, company_id, user_id)

    response, data = _approval_form(client, run_id)
    page = response.get_data(as_text=True)
    assert 'Missing TIN' in page
    assert 'Person2 Test' in page
    assert 'eTax' in page
    assert 'Ministry of Revenues' in page
    assert 'missing_tin_confirmed' in page
    assert 'missing_tin_fingerprint' in data

    data['password'] = PASSWORD
    refused = client.post('/payroll/approve', data=data, follow_redirects=True)
    assert refused.status_code == 200
    assert 'Approval stopped' in refused.get_data(as_text=True)
    assert 'Person2 Test' in refused.get_data(as_text=True)

    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        assert run.status == 'review'
        assert Payslip.query.filter_by(payroll_run_id=run_id, company_id=company_id).count() == 0
        assert _bypass_logs(company_id) == []


def test_direct_post_without_confirmation_is_refused_before_any_claim(app):
    """A crafted POST with no confirmation form fields is still refused server-side."""
    company_id, user_id, run_id, _ = _seed_approval(app, ['TIN-001', ''])
    client = _client(app, company_id, user_id)

    refused = client.post(
        '/payroll/approve',
        data={
            'run_id': str(run_id),
            'idempotency_key': str(uuid4()),
            'password': PASSWORD,
        },
        follow_redirects=True,
    )
    assert refused.status_code == 200
    page = refused.get_data(as_text=True)
    assert 'Approval stopped' in page
    assert 'Person2 Test' in page

    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        assert run.status == 'review'
        assert Payslip.query.filter_by(payroll_run_id=run_id, company_id=company_id).count() == 0
        assert _bypass_logs(company_id) == []


def test_checkbox_with_a_tampered_fingerprint_is_refused(app):
    company_id, user_id, run_id, _ = _seed_approval(app, ['TIN-001', ''])
    client = _client(app, company_id, user_id)
    _response, data = _approval_form(client, run_id)
    data['password'] = PASSWORD
    data['missing_tin_confirmed'] = 'yes'
    data['missing_tin_fingerprint'] = 'not-the-displayed-fingerprint'

    refused = client.post('/payroll/approve', data=data, follow_redirects=True)
    assert refused.status_code == 200
    assert 'Approval stopped' in refused.get_data(as_text=True)
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'review'
        assert _bypass_logs(company_id) == []


def test_confirmed_bypass_writes_exactly_one_audit_row(app):
    company_id, user_id, run_id, _ = _seed_approval(app, ['TIN-001', ''])
    client = _client(app, company_id, user_id)

    response, data = _approval_form(client, run_id)
    assert response.status_code == 200
    data['password'] = PASSWORD
    data['missing_tin_confirmed'] = 'yes'
    approved = client.post('/payroll/approve', data=data, follow_redirects=True)
    assert approved.status_code == 200
    assert 'Payroll approved' in approved.get_data(as_text=True)

    # A replay with the same idempotency key must not add a second audit row.
    client.post('/payroll/approve', data=data)

    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        assert run.status == 'completed'
        assert Payslip.query.filter_by(payroll_run_id=run_id, company_id=company_id).count() == 2

        logs = _bypass_logs(company_id)
        assert len(logs) == 1
        log = logs[0]
        assert log.action == 'TIN_MISSING_CONFIRMED'
        assert log.company_id == company_id
        assert log.user_id == user_id
        assert log.timestamp is not None
        assert log.details['company_id'] == company_id
        assert log.details['run_id'] == run_id
        assert log.details['reference'] == 'PR-TIN-TEST'
        assert log.details['period'] == '2026-07-01'
        assert log.details['accepted'] is True
        assert log.details['role'] == 'owner'
        assert log.details['approver_user_id'] == user_id
        assert log.details['employee_ids'] == ['EMP002']
        assert log.details['employees'] == [{'employee_id': 'EMP002', 'name': 'Person2 Test'}]


def test_all_employees_with_tin_have_no_warning_and_no_bypass_audit(app):
    company_id, user_id, run_id, _ = _seed_approval(app, ['TIN-001', 'TIN-002'])
    client = _client(app, company_id, user_id)

    response, data = _approval_form(client, run_id)
    page = response.get_data(as_text=True)
    assert 'Missing TIN' not in page
    assert 'missing_tin_confirmed' not in page
    assert 'missing_tin_fingerprint' not in data

    data['password'] = PASSWORD
    approved = client.post('/payroll/approve', data=data, follow_redirects=True)
    assert approved.status_code == 200
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).status == 'completed'
        assert _bypass_logs(company_id) == []


def test_erca_export_works_with_missing_tin_and_shows_warning(app):
    company_id, user_id, run_id, _ = _seed_approval(app, ['TIN-001', ''])
    client = _client(app, company_id, user_id)
    _approve(client, run_id, confirm=True)

    report_page = client.get(f'/reports?run_id={run_id}')
    assert report_page.status_code == 200
    body = report_page.get_data(as_text=True)
    assert 'Person2 Test' in body
    assert 'will not pass eTax' in body
    assert 'data-testid="missing-tin-notice"' in body

    warning = client.get(f'/reports/erca/{run_id}')
    assert warning.status_code == 200
    assert 'Person2 Test' in warning.get_data(as_text=True)

    export = client.get(f'/reports/erca/{run_id}?confirmed=1')
    assert export.status_code == 200
    assert export.mimetype.endswith('spreadsheetml.sheet')
    assert export.data


def test_tin_edit_after_approval_does_not_change_frozen_report(app):
    company_id, user_id, run_id, _ = _seed_approval(app, ['OLD-TIN-001'])
    client = _client(app, company_id, user_id)
    _approve(client, run_id, confirm=False)

    with app.app_context():
        employee = Employee.query.filter_by(company_id=company_id).one()
        employee.tin = 'NEW-TIN-001'
        db.session.commit()

        from payroll_engine.reports import generate_erca_report

        company = db.session.get(Company, company_id)
        run = db.session.get(PayrollRun, run_id)
        assert run.status == 'completed'
        import openpyxl

        workbook = openpyxl.load_workbook(
            io.BytesIO(generate_erca_report(run.payslips, company.name, 'July 2026', company=company))
        )
        values = [str(cell.value) for row in workbook.active.iter_rows() for cell in row if cell.value is not None]
        assert 'OLD-TIN-001' in values
        assert 'NEW-TIN-001' not in values


def test_incomplete_three_part_name_is_a_non_blocking_warning(app):
    company_id, _user_id, run_id, _ = _seed_approval(app, ['TIN-001'], first_names={1: 'Abebe'})
    with app.app_context():
        employee = Employee.query.filter_by(company_id=company_id).one()
        run = db.session.get(PayrollRun, run_id)
        db.session.add(
            Payslip(
                payroll_run_id=run.id,
                employee_id=employee.id,
                company_id=company_id,
                gross_salary=Decimal('10000.00'),
                tax=Decimal('1500.00'),
                employee_pension=Decimal('700.00'),
                employer_pension=Decimal('1100.00'),
                net_pay=Decimal('7800.00'),
            )
        )
        db.session.commit()

        from payroll_engine import models
        from payroll_engine.exceptions import classify_exceptions

        report = classify_exceptions(run_id, company_id, db, models)
        issue = next(i for i in report.issues if i.code == 'INCOMPLETE_NAME')
        assert issue.severity == 'medium'
        assert issue.blocking is False
        assert 'Abebe Test' in issue.description
        assert 'three-part' in issue.description.lower() or "father's name" in issue.description.lower()


def test_tin_format_hook_is_open_and_enforces_nothing(app):
    from payroll_engine.services.tin_compliance import tin_format_warning

    assert tin_format_warning('') is None
    assert tin_format_warning('1') is None
    assert tin_format_warning('not-a-tin-!!!') is None
    assert tin_format_warning('0123456789') is None


def test_validation_missing_tin_message_names_employee_and_etax(app):
    from payroll_engine.services.tin_compliance import MISSING_TIN_HINT, MISSING_TIN_REQUIREMENT

    with app.app_context():
        results = validate_payroll_data(
            [
                {
                    'id': 'EMP900',
                    'name': 'Validation Person',
                    'basic': 10000,
                    'allowances': 0,
                    'gross': 10000,
                    'taxable': 9300,
                    'tax': 1500,
                    'pension_employee': 700,
                    'pension_employer': 1100,
                    'net': 7800,
                    'tin': '',
                    'bank': 'SYNTHETIC-BANK',
                }
            ]
        )
    missing = [result for result in results if result.rule_code == 'MISSING_TIN']
    assert len(missing) == 1
    assert 'Validation Person' in missing[0].message
    assert MISSING_TIN_REQUIREMENT in missing[0].message
    assert missing[0].hint == MISSING_TIN_HINT


def test_review_exception_uses_the_same_missing_tin_wording(app):
    from payroll_engine.services.tin_compliance import MISSING_TIN_REQUIREMENT, missing_tin_message

    company_id, _user_id, run_id, _ = _seed_approval(app, [''])
    with app.app_context():
        employee = Employee.query.filter_by(company_id=company_id).one()
        run = db.session.get(PayrollRun, run_id)
        db.session.add(
            Payslip(
                payroll_run_id=run.id,
                employee_id=employee.id,
                company_id=company_id,
                gross_salary=Decimal('10000.00'),
                tax=Decimal('1500.00'),
                employee_pension=Decimal('700.00'),
                employer_pension=Decimal('1100.00'),
                net_pay=Decimal('7800.00'),
            )
        )
        db.session.commit()

        from payroll_engine import models
        from payroll_engine.exceptions import classify_exceptions

        report = classify_exceptions(run_id, company_id, db, models)
        issue = next(i for i in report.issues if i.code == 'MISSING_TIN')
        assert issue.description == missing_tin_message(employee.name)
        assert MISSING_TIN_REQUIREMENT in issue.description


def test_missing_tin_i18n_keys_exist_in_english_amharic_and_oromo(app):
    from payroll_engine.i18n import STRINGS, get_string
    from payroll_engine.i18n_om import STRINGS_OM

    keys = (
        'missing_tin_warning_title',
        'missing_tin_warning_body',
        'missing_tin_warning_default',
        'missing_tin_confirm_label',
        'missing_tin_confirm_required',
        'missing_tin_go_back',
        'missing_tin_approve_anyway',
        'missing_tin_export_warning_title',
        'missing_tin_export_warning_body',
    )
    for key in keys:
        assert STRINGS.get(key), f'Missing Amharic copy for {key}'
        assert STRINGS_OM.get(key), f'Missing Afaan Oromoo copy for {key}'
        assert get_string(key, 'en') != key
        assert get_string(key, 'am') == STRINGS[key]
        assert get_string(key, 'om') == STRINGS_OM[key]
