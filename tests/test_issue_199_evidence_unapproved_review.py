"""Issue #199: evidence before approval uses saved review rows.

All people, companies, credentials and amounts in this file are synthetic.
"""

import os
import sys
from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')
os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 64)

from payroll_engine import cockpits, create_app, dashboard_api, db, models, trust_cache
from payroll_engine.evidence import FAIL, PASS, collect_evidence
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
from payroll_engine.services.worksheet_review import create_review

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
FROZEN_TODAY = date(2026, 12, 26)


class _Dec26Date(date):
    @classmethod
    def today(cls):
        return FROZEN_TODAY


@pytest.fixture
def frozen_dec_26(monkeypatch):
    for target in (
        'payroll_engine.payroll_bp.date',
        'payroll_engine.services.payroll_workflow.date',
        'payroll_engine.services.payroll_service.date',
        'payroll_engine.services.proactive.date',
        'payroll_engine.validation.date',
    ):
        monkeypatch.setattr(target, _Dec26Date)
    return FROZEN_TODAY


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///:memory:')
    monkeypatch.setenv('UPLOAD_FOLDER', str(tmp_path))
    monkeypatch.setattr('payroll_engine.services.proactive.send_compliance_nudges', lambda *a, **k: [])
    trust_cache.invalidate_trust_cache()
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
                version_name='issue-199-synthetic-rule',
                effective_date=date(1900, 1, 1),
                status='active',
                rules_json=RULES,
            )
        )
        db.session.commit()
        yield application
        trust_cache.invalidate_trust_cache()
        db.session.remove()
        db.drop_all()


def _seed_company(app):
    with app.app_context():
        company = Company(name='Issue 199 Synthetic PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='issue199-owner@example.invalid', role='owner')
        owner.set_password(PASSWORD)
        accountant = User(company_id=company.id, email='issue199-accountant@example.invalid', role='accountant')
        accountant.set_password(PASSWORD)
        db.session.add_all([owner, accountant])
        db.session.flush()
        db.session.add_all(
            [
                UserCompany(user_id=owner.id, company_id=company.id, role='owner'),
                UserCompany(user_id=accountant.id, company_id=company.id, role='accountant'),
            ]
        )
        db.session.commit()
        return company.id, owner.id, accountant.id


def _add_employee(app, company_id, code, name, start_date=date(2026, 11, 1), basic='10000'):
    with app.app_context():
        employee = Employee(
            company_id=company_id,
            employee_id=code,
            name=name,
            phone='0911000000',
            start_date=start_date,
            basic_salary=Decimal(basic),
            allowances=Decimal('0'),
            employee_type='monthly',
            tin='1234567890',
            bank_or_telebirr='cbe:1000123456789',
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


def _upload_run(app, client, company_id, rows):
    lines = ['employee_id,name,basic_salary,allowances,tin,bank_or_telebirr,start_date']
    lines.extend(
        f'{code},{name},10000,0,1234567890,cbe:1000123456789,{start_date.isoformat()}'
        for code, name, start_date in rows
    )
    uploaded = client.post(
        '/payroll',
        data={'file': (BytesIO(('\n'.join(lines) + '\n').encode()), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert uploaded.status_code == 200, uploaded.get_data(as_text=True)[:500]
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=company_id).order_by(PayrollRun.id.desc()).first()
        assert run is not None
        assert run.source == 'upload'
        assert run.status == 'review'
        return run.id


def _manual_review_run(app, company_id, *, status='review', source='upload', draft_rows=None):
    with app.app_context():
        run = PayrollRun(
            company_id=company_id,
            run_date=FROZEN_TODAY,
            status=status,
            source=source,
            period='2018-04',
            reference=f'SYN-{company_id}-{status}',
        )
        db.session.add(run)
        db.session.flush()
        if draft_rows is not None:
            db.session.add(PayrollDraft(company_id=company_id, payroll_run_id=run.id, employee_data=draft_rows))
        db.session.commit()
        return run.id


def _signal(report, name):
    return next(signal for signal in report.signals if signal.name == name)


def _spreadsheet_review_run(app, company_id, owner_id):
    with app.app_context():
        run = create_review(company_id, owner_id, date(2026, 11, 1))
        db.session.commit()
        assert run.source == 'spreadsheet'
        assert run.status == 'review'
        return run.id


def _seed_two_eligible_and_future_hire(app, company_id):
    _add_employee(app, company_id, 'ELIG-1', 'Synthetic Eligible One')
    _add_employee(app, company_id, 'ELIG-2', 'Synthetic Eligible Two')
    _add_employee(app, company_id, 'FUTURE-3', 'Synthetic Future Three', start_date=date(2027, 1, 15))


@pytest.mark.parametrize('status', ['review', 'pending_approval'])
def test_uploaded_review_evidence_uses_saved_draft_and_excludes_future_hire(app, frozen_dec_26, status):
    company_id, owner_id, _accountant_id = _seed_company(app)
    _seed_two_eligible_and_future_hire(app, company_id)
    client = _client(app, company_id, owner_id)
    run_id = _upload_run(
        app,
        client,
        company_id,
        [
            ('ELIG-1', 'Synthetic Eligible One', date(2026, 11, 1)),
            ('ELIG-2', 'Synthetic Eligible Two', date(2026, 11, 1)),
        ],
    )
    if status != 'review':
        with app.app_context():
            run = db.session.get(PayrollRun, run_id)
            run.status = status
            db.session.commit()

    with app.app_context():
        report = collect_evidence(run_id, company_id, db, models)

    employees = _signal(report, 'All employees processed')
    assert employees.status == PASS
    assert '2/2' in employees.detail
    assert 'Future' not in (employees.detail or '')
    validation = _signal(report, 'No validation errors')
    assert validation.status == PASS
    balanced = _signal(report, 'Payroll balanced')
    assert balanced.status == PASS
    assert '20,000.00' in balanced.detail


def test_uploaded_review_names_truly_missing_eligible_employee(app, frozen_dec_26):
    company_id, owner_id, _accountant_id = _seed_company(app)
    _add_employee(app, company_id, 'ELIG-1', 'Synthetic Eligible One')
    _add_employee(app, company_id, 'ELIG-2', 'Synthetic Eligible Two')
    _add_employee(app, company_id, 'ELIG-3', 'Synthetic Eligible Three')
    client = _client(app, company_id, owner_id)
    run_id = _upload_run(
        app,
        client,
        company_id,
        [
            ('ELIG-1', 'Synthetic Eligible One', date(2026, 11, 1)),
            ('ELIG-2', 'Synthetic Eligible Two', date(2026, 11, 1)),
        ],
    )

    with app.app_context():
        report = collect_evidence(run_id, company_id, db, models)

    employees = _signal(report, 'All employees processed')
    assert employees.status == FAIL
    assert employees.blocking is True
    assert employees.explanation == '1 active employee(s) are missing from this payroll run.'
    assert '2/3 employees' in employees.detail
    assert 'Synthetic Eligible Three' in employees.detail


def test_review_validation_errors_use_saved_draft_amounts(app, frozen_dec_26):
    company_id, _owner_id, _accountant_id = _seed_company(app)
    _add_employee(app, company_id, 'NEG-1', 'Synthetic Negative Net')
    _add_employee(app, company_id, 'HIGH-2', 'Synthetic Net Above Gross')
    rows = [
        {
            'id': 'NEG-1',
            'name': 'Synthetic Negative Net',
            'gross': 10000,
            'tax': 1500,
            'pension_employee': 700,
            'net': -100,
        },
        {
            'id': 'HIGH-2',
            'name': 'Synthetic Net Above Gross',
            'gross': 10000,
            'tax': 1000,
            'pension_employee': 700,
            'net': 12000,
        },
    ]
    run_id = _manual_review_run(app, company_id, draft_rows=rows)

    with app.app_context():
        report = collect_evidence(run_id, company_id, db, models)

    validation = _signal(report, 'No validation errors')
    assert validation.status == FAIL
    assert validation.blocking is True
    assert '2 validation error(s) found' in validation.explanation
    assert 'Synthetic Negative Net: negative net pay' in validation.detail
    assert 'Synthetic Net Above Gross: net exceeds gross' in validation.detail


def test_review_balance_accounts_for_every_stored_deduction(app, frozen_dec_26):
    company_id, _owner_id, _accountant_id = _seed_company(app)
    _add_employee(app, company_id, 'DED-1', 'Synthetic Deduction Person')
    rows = [
        {
            'id': 'DED-1',
            'name': 'Synthetic Deduction Person',
            'gross': 10000,
            'tax': 1500,
            'pension_employee': 700,
            'total_deductions': 300,
            'sick_leave_reduction': 100,
            'unpaid_leave_reduction': 200,
            'net': 7200,
        }
    ]
    run_id = _manual_review_run(app, company_id, draft_rows=rows)

    with app.app_context():
        report = collect_evidence(run_id, company_id, db, models)

    balanced = _signal(report, 'Payroll balanced')
    assert balanced.status == PASS
    assert '10,000.00' in balanced.detail
    assert '7,200.00' in balanced.detail
    assert _signal(report, 'No validation errors').status == PASS


def test_review_balance_fails_when_stored_deductions_are_not_reflected(app, frozen_dec_26):
    company_id, _owner_id, _accountant_id = _seed_company(app)
    _add_employee(app, company_id, 'BADBAL-1', 'Synthetic Unbalanced Person')
    rows = [
        {
            'id': 'BADBAL-1',
            'name': 'Synthetic Unbalanced Person',
            'gross': 10000,
            'tax': 1500,
            'pension_employee': 700,
            'total_deductions': 300,
            'sick_leave_reduction': 100,
            'unpaid_leave_reduction': 200,
            'net': 7500,
        }
    ]
    run_id = _manual_review_run(app, company_id, draft_rows=rows)

    with app.app_context():
        report = collect_evidence(run_id, company_id, db, models)

    balanced = _signal(report, 'Payroll balanced')
    assert balanced.status == FAIL
    assert balanced.blocking is True


@pytest.mark.parametrize('status', ['review', 'pending_approval'])
@pytest.mark.parametrize('draft_kind', ['missing', 'empty'])
def test_unapproved_run_without_saved_rows_fails_all_three_checks(app, frozen_dec_26, status, draft_kind):
    company_id, _owner_id, _accountant_id = _seed_company(app)
    _add_employee(app, company_id, 'ELIG-1', 'Synthetic Eligible One')
    if draft_kind == 'missing':
        run_id = _manual_review_run(app, company_id, status=status)
    else:
        run_id = _manual_review_run(app, company_id, status=status, draft_rows=[])

    with app.app_context():
        report = collect_evidence(run_id, company_id, db, models)

    for name in ('All employees processed', 'No validation errors', 'Payroll balanced'):
        signal = _signal(report, name)
        assert signal.status == FAIL, name
        assert signal.blocking is True, name


def test_review_draft_is_company_scoped(app, frozen_dec_26):
    company_id, _owner_id, _accountant_id = _seed_company(app)
    _add_employee(app, company_id, 'ELIG-1', 'Synthetic Eligible One')
    with app.app_context():
        other = Company(name='Issue 199 Other Synthetic PLC', country='ET', currency='ETB')
        db.session.add(other)
        db.session.flush()
        other_id = other.id
        db.session.commit()
    run_id = _manual_review_run(app, company_id)
    with app.app_context():
        db.session.add(
            PayrollDraft(
                company_id=other_id,
                payroll_run_id=run_id,
                employee_data=[
                    {
                        'id': 'ELIG-1',
                        'name': 'Synthetic Eligible One',
                        'gross': 10000,
                        'tax': 1500,
                        'pension_employee': 700,
                        'net': 7800,
                    }
                ],
            )
        )
        db.session.commit()

    with app.app_context():
        report = collect_evidence(run_id, company_id, db, models)

    for name in ('All employees processed', 'No validation errors', 'Payroll balanced'):
        assert _signal(report, name).status == FAIL, name


@pytest.mark.parametrize('status', ['completed', 'locked'])
def test_completed_and_locked_runs_keep_payslip_behaviour(app, frozen_dec_26, status):
    company_id, _owner_id, _accountant_id = _seed_company(app)
    employee_pk = _add_employee(app, company_id, 'DONE-1', 'Synthetic Completed Person')
    with app.app_context():
        run = PayrollRun(
            company_id=company_id,
            run_date=FROZEN_TODAY,
            status=status,
            source='upload',
            period='2018-05',
            reference=f'SYN-{status}',
        )
        db.session.add(run)
        db.session.flush()
        db.session.add(
            Payslip(
                company_id=company_id,
                payroll_run_id=run.id,
                employee_id=employee_pk,
                gross_salary=Decimal('10000'),
                tax=Decimal('1500'),
                employee_pension=Decimal('700'),
                employer_pension=Decimal('1100'),
                net_pay=Decimal('7800'),
            )
        )
        db.session.add(
            PayrollDraft(
                company_id=company_id,
                payroll_run_id=run.id,
                employee_data=[
                    {
                        'id': 'DONE-1',
                        'name': 'Synthetic Completed Person',
                        'gross': 5000,
                        'tax': 0,
                        'pension_employee': 0,
                        'net': 5000,
                    }
                ],
            )
        )
        db.session.commit()
        run_id = run.id

    with app.app_context():
        report = collect_evidence(run_id, company_id, db, models)

    assert _signal(report, 'All employees processed').status == PASS
    balanced = _signal(report, 'Payroll balanced')
    assert balanced.status == PASS
    assert '10,000.00' in balanced.detail
    assert '5,000.00' not in balanced.detail


def test_api_review_evidence_for_uploaded_and_spreadsheet_sources(app, frozen_dec_26):
    company_id, owner_id, _accountant_id = _seed_company(app)
    _seed_two_eligible_and_future_hire(app, company_id)
    client = _client(app, company_id, owner_id)
    upload_run_id = _upload_run(
        app,
        client,
        company_id,
        [
            ('ELIG-1', 'Synthetic Eligible One', date(2026, 11, 1)),
            ('ELIG-2', 'Synthetic Eligible Two', date(2026, 11, 1)),
        ],
    )
    spreadsheet_run_id = _spreadsheet_review_run(app, company_id, owner_id)

    for run_id in (upload_run_id, spreadsheet_run_id):
        trust_cache.invalidate_trust_cache()
        response = client.get(f'/api/v1/payroll-runs/{run_id}/review')
        assert response.status_code == 200, response.get_data(as_text=True)[:400]
        payload = response.get_json()
        assert payload['errors'] == {}
        signals = {signal['name']: signal for signal in payload['evidence']['signals']}
        assert signals['All employees processed']['status'] == PASS
        assert '2/2' in signals['All employees processed']['detail']
        assert signals['No validation errors']['status'] == PASS
        assert signals['Payroll balanced']['status'] == PASS


def test_spreadsheet_review_page_keeps_review_evidence(app, frozen_dec_26):
    company_id, owner_id, _accountant_id = _seed_company(app)
    _seed_two_eligible_and_future_hire(app, company_id)
    client = _client(app, company_id, owner_id)
    run_id = _spreadsheet_review_run(app, company_id, owner_id)

    response = client.get(f'/payroll/runs/{run_id}/review')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'Employees in saved review' in html
    assert 'Saved amounts balanced' in html


@pytest.mark.parametrize('source', ['upload', 'spreadsheet'])
def test_dashboard_and_cockpit_evidence_for_both_sources(app, frozen_dec_26, source):
    company_id, owner_id, _accountant_id = _seed_company(app)
    _seed_two_eligible_and_future_hire(app, company_id)
    client = _client(app, company_id, owner_id)
    if source == 'upload':
        run_id = _upload_run(
            app,
            client,
            company_id,
            [
                ('ELIG-1', 'Synthetic Eligible One', date(2026, 11, 1)),
                ('ELIG-2', 'Synthetic Eligible Two', date(2026, 11, 1)),
            ],
        )
    else:
        run_id = _spreadsheet_review_run(app, company_id, owner_id)

    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        company = db.session.get(Company, company_id)

        # Dashboard accountant metric reads collect_evidence; the dashboard's
        # recent_runs list itself only selects completed/locked runs.
        dashboard_metrics = dashboard_api._accountant_metrics(run, company_id, db, models)
        trust_metric = next(metric for metric in dashboard_metrics if metric['name'] == 'Trust Evidence')
        assert trust_metric['value'] == 100.0

        cockpit = cockpits._build_accountant_view(company_id, company, run, db, models)
        assert cockpit.evidence_passed == cockpit.evidence_total
        assert cockpit.evidence_total >= 8
