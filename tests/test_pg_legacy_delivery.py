"""A PDF queue failure cannot undo committed legacy payroll money."""

from datetime import date
from decimal import Decimal

import pytest
from helpers import salary_change_credentials
from test_pg_spreadsheet_inputs import PG_URL

from payroll_engine import db
from payroll_engine.models import (
    AuditLog,
    EmployeeDeduction,
    PayrollDraft,
    PayrollRun,
    Payslip,
    PayslipGenerationJob,
)
from payroll_engine.payroll import calculate_payroll
from payroll_engine.services.payroll_service import process_payroll

pytest_plugins = ('test_pg_spreadsheet_inputs',)
pytestmark = pytest.mark.skipif(not PG_URL.startswith('postgresql'), reason='Requires disposable TEST_DATABASE_URL')


def test_committed_legacy_payroll_survives_pdf_queue_failure_and_retry(worksheet, monkeypatch):
    app, client, ids, engine, _cfg = worksheet
    monkeypatch.setattr('payroll_engine.webhooks.fire_webhook', lambda *args, **kwargs: None)
    monkeypatch.setattr('payroll_engine.tasks._get_queue', lambda: None)
    with app.app_context():
        calculation = calculate_payroll(Decimal('10000'), Decimal('2000'))
        run = PayrollRun(
            company_id=ids['company'],
            run_date=date.today(),
            period='2019-01',
            reference='LEGACY-DELIVERY',
            source='upload',
            status='pending_approval',
        )
        db.session.add(run)
        db.session.flush()
        rid = run.id
        row = {
            'id': 'SHEET1',
            'name': 'Synthetic monthly',
            'basic': '10000',
            'allowances': '2000',
            'bank': 'cbe:1000123456789',
            'tin': '1234567890',
        }
        row.update(
            {key: float(calculation[key]) for key in ('gross', 'tax', 'pension_employee', 'pension_employer', 'net')}
        )
        db.session.add(PayrollDraft(company_id=ids['company'], payroll_run_id=rid, employee_data=[row]))
        deduction = EmployeeDeduction(
            company_id=ids['company'],
            employee_id=ids['employee'],
            deduction_type='loan',
            label='Synthetic loan',
            start_date=date.today().replace(day=1),
            amount=100,
            tracking_mode='declining',
            remaining_balance=500,
            is_active=True,
        )
        db.session.add(deduction)
        db.session.commit()
        deduction_id = deduction.id
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=ids['company'], id=rid).with_for_update().one()
        result = process_payroll(
            run,
            ids['company'],
            ids['user'],
            'synthetic@example.invalid',
            '127.0.0.1',
            salary_credentials=salary_change_credentials('Synthetic1!'),
        )
        assert result.success, result.error or result.message
        assert db.session.get(PayrollRun, rid).status == 'completed'
        assert db.session.get(PayrollRun, rid).disbursement_status == 'pending'
        ps = Payslip.query.filter_by(company_id=ids['company'], payroll_run_id=rid).one()
        assert ps.net_pay == calculation['net'] - Decimal('100')
        assert db.session.get(EmployeeDeduction, deduction_id).remaining_balance == Decimal('400')
        assert AuditLog.query.filter_by(company_id=ids['company'], action='payroll_run_completed').count() == 1
        assert AuditLog.query.filter_by(company_id=ids['company'], action='payroll_run_failed').count() == 0
    assert (
        client.post('/payroll/approve', data={'run_id': rid, **salary_change_credentials('Synthetic1!')}).status_code
        == 302
    )
    with app.app_context():
        assert Payslip.query.filter_by(company_id=ids['company'], payroll_run_id=rid).count() == 1
        assert db.session.get(EmployeeDeduction, deduction_id).remaining_balance == Decimal('400')
        run = db.session.get(PayrollRun, rid)
        assert run.status == 'completed'
        # Direct process_payroll records the delivery intent only; the
        # approval route (or a retry) creates the recoverable batch.
        assert run.pdf_pending is True
        assert run.pdf_batch_id is None
    # The approval replay is idempotent; retrying PDFs while Redis is still
    # unavailable binds one recoverable batch and keeps it pending.
    retry = client.post(f'/payroll/{rid}/retry-pdfs')
    assert retry.status_code == 302
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is True
        batch_id = run.pdf_batch_id
        assert batch_id
        jobs = PayslipGenerationJob.query.filter_by(company_id=ids['company'], batch_id=batch_id).all()
        assert len(jobs) == 1
        assert jobs[0].status == 'queued'
    # Another retry reuses the same batch and job row.
    retry = client.post(f'/payroll/{rid}/retry-pdfs')
    assert retry.status_code == 302
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is True
        assert run.pdf_batch_id == batch_id
        assert PayslipGenerationJob.query.filter_by(company_id=ids['company'], batch_id=batch_id).count() == 1
    # Independent connection verifies durable commit rather than identity-map state.
    from sqlalchemy import text

    with engine.connect() as connection:
        assert (
            connection.execute(text('SELECT status FROM payroll_run WHERE id=:id'), {'id': rid}).scalar_one()
            == 'completed'
        )


def test_legacy_failure_rolls_back_key_and_retry_notifies_only_after_commit(worksheet, monkeypatch):
    from uuid import uuid4

    from sqlalchemy import text

    from payroll_engine.models import Company, Employee
    from payroll_engine.services import payroll_service

    app, client, ids, engine, _cfg = worksheet
    monkeypatch.setattr('payroll_engine.tasks._get_queue', lambda: None)
    monkeypatch.setattr('payroll_engine.webhooks.fire_webhook', lambda *args, **kwargs: None)
    messages = []

    def send(phone, message):
        with engine.connect() as conn:
            status = conn.execute(text('SELECT status FROM payroll_run WHERE id=:id'), {'id': rid}).scalar_one()
        messages.append((status, phone))

    monkeypatch.setattr('payroll_engine.notifications.send_whatsapp', send)
    with app.app_context():
        company = db.session.get(Company, ids['company'])
        company.salary_notifications_enabled = True
        employee = db.session.get(Employee, ids['employee'])
        employee.user_id = ids['user']
        employee.phone = '0911000000'
        calculation = calculate_payroll(Decimal('10000'), Decimal('2000'))
        run = PayrollRun(
            company_id=ids['company'], run_date=date.today(), period='2019-02', source='upload', status='review'
        )
        db.session.add(run)
        db.session.flush()
        rid = run.id
        row = {'id': 'SHEET1', 'name': 'Synthetic monthly', 'basic': '10000', 'allowances': '2000', 'tin': '1234567890'}
        row.update(
            {key: float(calculation[key]) for key in ('gross', 'tax', 'pension_employee', 'pension_employer', 'net')}
        )
        db.session.add(PayrollDraft(company_id=ids['company'], payroll_run_id=rid, employee_data=[row]))
        db.session.commit()

    original_score = payroll_service.compute_compliance_score
    monkeypatch.setattr(
        payroll_service,
        'compute_compliance_score',
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError('synthetic failure')),
    )
    key = str(uuid4())
    body = {'run_id': str(rid), **salary_change_credentials('Synthetic1!')}
    assert client.post('/payroll/approve', data=body, headers={'Idempotency-Key': key}).status_code == 302
    with engine.connect() as conn:
        assert conn.execute(text('SELECT status FROM payroll_run WHERE id=:id'), {'id': rid}).scalar_one() == 'review'
        assert (
            conn.execute(text('SELECT count(*) FROM payslip WHERE payroll_run_id=:id'), {'id': rid}).scalar_one() == 0
        )
        assert (
            conn.execute(
                text('SELECT count(*) FROM approval_idempotency WHERE payroll_run_id=:id'), {'id': rid}
            ).scalar_one()
            == 0
        )
    assert not messages
    monkeypatch.setattr(payroll_service, 'compute_compliance_score', original_score)
    assert client.post('/payroll/approve', data=body, headers={'Idempotency-Key': key}).status_code == 302
    assert messages == [('completed', '0911000000')]
    with engine.connect() as conn:
        assert (
            conn.execute(text('SELECT count(*) FROM payslip WHERE payroll_run_id=:id'), {'id': rid}).scalar_one() == 1
        )


def test_legacy_undo_preserves_approved_facts_and_consumed_balance(worksheet, monkeypatch):
    """Undo must not discard the evidence of an already-consumed loan."""
    from sqlalchemy import text

    app, client, ids, engine, _cfg = worksheet
    monkeypatch.setattr('payroll_engine.tasks._get_queue', lambda: None)
    monkeypatch.setattr('payroll_engine.webhooks.fire_webhook', lambda *args, **kwargs: None)
    with app.app_context():
        calculation = calculate_payroll(Decimal('10000'), Decimal('2000'))
        run = PayrollRun(
            company_id=ids['company'], run_date=date.today(), period='2019-03', source='upload', status='review'
        )
        db.session.add(run)
        db.session.flush()
        rid = run.id
        row = {'id': 'SHEET1', 'name': 'Synthetic monthly', 'basic': '10000', 'allowances': '2000', 'tin': '1234567890'}
        row.update(
            {key: float(calculation[key]) for key in ('gross', 'tax', 'pension_employee', 'pension_employer', 'net')}
        )
        db.session.add(PayrollDraft(company_id=ids['company'], payroll_run_id=rid, employee_data=[row]))
        loan = EmployeeDeduction(
            company_id=ids['company'],
            employee_id=ids['employee'],
            deduction_type='loan',
            label='Synthetic loan',
            start_date=date.today().replace(day=1),
            amount=100,
            tracking_mode='declining',
            remaining_balance=500,
            is_active=True,
        )
        db.session.add(loan)
        db.session.commit()
        loan_id = loan.id
    assert (
        client.post('/payroll/approve', data={'run_id': rid, **salary_change_credentials('Synthetic1!')}).status_code
        == 302
    )
    with engine.connect() as conn:
        assert conn.execute(
            text('SELECT remaining_balance FROM employee_deduction WHERE id=:id'), {'id': loan_id}
        ).scalar_one() == Decimal('400')
    response = client.post(f'/payroll/{rid}/undo-approval', follow_redirects=True)
    with engine.connect() as conn:
        state = conn.execute(text('SELECT status FROM payroll_run WHERE id=:id'), {'id': rid}).scalar_one()
        count = conn.execute(text('SELECT count(*) FROM payslip WHERE payroll_run_id=:id'), {'id': rid}).scalar_one()
        remaining = conn.execute(
            text('SELECT remaining_balance FROM employee_deduction WHERE id=:id'), {'id': loan_id}
        ).scalar_one()
        assert (state, count, remaining) == ('completed', 1, Decimal('400'))
    assert b'Undo is unavailable' in response.data
