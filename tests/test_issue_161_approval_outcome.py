"""Issue #161 rework: approval outcome recovery, PDF batch recovery, notifications.

Covers:
- approval succeeds even when Redis/notification delivery fails
- one recoverable PDF batch per run, committed before enqueue, pending until generated
- repeated retries never create duplicate job rows or RQ jobs
- status endpoint shape, role and company guards; no-JS approved page
- JSON approval outcomes distinguish known failure from unknown
- employee salary WhatsApps are opt-in and have one post-commit path
- notification logs contain IDs/counts only (no phone, name or provider payload)
"""

import io
import logging
import os
import uuid
import zipfile
from datetime import UTC, date, datetime
from unittest.mock import MagicMock, patch

import pytest
from helpers import write_synthetic_pdf
from helpers_synthetic_month import (
    CASES,
    PASSWORD,
    PERIOD,
    Inputs,
    MonthDate,
    client_for,
    make_app,
    seed_month,
)

from payroll_engine import db
from payroll_engine.models import (
    Company,
    Employee,
    PayrollRun,
    Payslip,
    PayslipGenerationJob,
    User,
    UserCompany,
)


@pytest.fixture
def approval_app(monkeypatch, tmp_path):
    import config

    monkeypatch.setenv('FLASK_ENV', 'testing')
    monkeypatch.setattr(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
    app = make_app('sqlite:///:memory:', tmp_path)
    yield app
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def _review_month(app):
    """Drive the synthetic month to the confirmation screen without approving."""
    company_id, user_id, employees = seed_month(app)
    client = client_for(app, company_id, user_id)
    data = {'period_start': PERIOD.isoformat(), 'action': 'calculate', 'emp_id': [str(e) for e in employees]}
    for index, employee_id in enumerate(employees, 1):
        for key in ('ot_day', 'ot_night', 'ot_holiday', 'ot_rest', 'absences', 'advance', 'bonus'):
            data[f'emp_{employee_id}_{key}'] = '0'
        if index == 6:
            data[f'emp_{employee_id}_absences'] = '2'
        if index == 9:
            data[f'emp_{employee_id}_ot_day'] = '4'

    with (
        patch('payroll_engine.services.worksheet.date', MonthDate),
        patch('payroll_engine.payroll_bp.date', MonthDate),
    ):
        assert client.post('/payroll/spreadsheet', data=data).status_code == 302
        assert client.post('/payroll/spreadsheet/review', data={'period_start': PERIOD.isoformat()}).status_code == 302
        with app.app_context():
            run = PayrollRun.query.filter_by(company_id=company_id, source='spreadsheet').one()
            run_id = run.id
            assert run.status == 'review'
        assert client.post(f'/payroll/runs/{run_id}/submit').status_code == 302
        confirmation = client.get(f'/payroll/{run_id}/confirm')
        assert confirmation.status_code == 200
        inputs = Inputs(confirmation.get_data(as_text=True)).values
        approval = {key: inputs[key] for key in ('run_id', 'run_version', 'idempotency_key')}
        approval['password'] = PASSWORD
    return company_id, user_id, run_id, approval, employees


def _approve(app, cid, uid, approval, headers=None):
    client = client_for(app, cid, uid)
    return client.post('/payroll/approve', data=approval, headers=headers or {})


def _complete(app):
    from helpers_synthetic_month import complete_month

    return complete_month(app)


def _second_company_user(app, role='owner', salary_notifications_enabled=False):
    with app.app_context():
        company = Company(
            name=f'Other {role} Co',
            country='ET',
            currency='ETB',
            salary_notifications_enabled=salary_notifications_enabled,
        )
        db.session.add(company)
        db.session.flush()
        user = User(
            company_id=company.id,
            email=f'{role}-{uuid.uuid4().hex}@example.invalid',
            role=role,
            password_hash='synthetic-unused-hash',
        )
        db.session.add(user)
        db.session.flush()
        db.session.add(UserCompany(user_id=user.id, company_id=company.id, role=role))
        db.session.commit()
        return company.id, user.id


def _basic_company(app, role='owner', salary_notifications_enabled=False):
    return _second_company_user(app, role=role, salary_notifications_enabled=salary_notifications_enabled)


def _completed_run_without_payslips(app, company_id, user_id, status='locked'):
    with app.app_context():
        run = PayrollRun(
            company_id=company_id,
            run_date=date(2026, 11, 1),
            period='2019-11',
            reference='SYN-161',
            source='spreadsheet',
            status=status,
            approved_by=user_id,
            approved_at=datetime.now(UTC).replace(tzinfo=None),
            disbursement_status='pending',
        )
        db.session.add(run)
        db.session.commit()
        return run.id


def _fake_queue(active=False, enqueue_id='rq-synthetic-1'):
    queue = MagicMock()
    if active:
        active_job = MagicMock()
        active_job.get_status.return_value = 'queued'
        queue.fetch_job.return_value = active_job
    else:
        queue.fetch_job.return_value = None
    queue.enqueue.return_value = MagicMock(id=enqueue_id)
    return queue


def _queue_with_job_status(status):
    queue = MagicMock()
    job = MagicMock()
    job.get_status.return_value = status
    queue.fetch_job.return_value = job
    queue.enqueue.return_value = MagicMock(id='rq-retry-1')
    return queue


def _fake_pdf_writer(fail_employee_id=None):
    def fake_generate(emp_data, company=None, output_dir=None, file_key=None):
        if fail_employee_id and emp_data.get('id') == fail_employee_id:
            raise RuntimeError(f'synthetic PDF failure for {fail_employee_id}')
        return write_synthetic_pdf(
            os.path.join(output_dir, f'{file_key}.pdf'),
            f'Payslip {emp_data.get("id")} Synthetic NET PAY',
        )

    return fake_generate


# ─── PDF batch recovery ───


def test_approval_with_redis_down_keeps_one_recoverable_batch_pending(approval_app):
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.status == 'locked'
        assert run.pdf_batch_id
        assert run.pdf_pending is True
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=run.pdf_batch_id).all()
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert len(jobs) == len(payslips) == len(CASES)
        assert {job.status for job in jobs} == {'queued'}
        assert {job.rq_job_id for job in jobs} == {'never-sent'}
        batch_id = run.pdf_batch_id

    html = client_for(app, cid, uid).get(f'/payroll/runs/{rid}').get_data(as_text=True)
    assert 'Payslips pending, retry' in html
    assert f'/payroll/{rid}/retry-pdfs' in html
    assert batch_id


def test_approval_enqueues_one_job_for_the_whole_run_and_stays_pending(approval_app):
    queue = _fake_queue(active=False, enqueue_id='rq-approval-1')
    with patch('payroll_engine.tasks._get_queue', return_value=queue):
        app, cid, _uid, rid, _totals = approval_app, *_complete(approval_app)

    assert queue.enqueue.call_count == 1
    args, kwargs = queue.enqueue.call_args
    assert args[0] == 'payroll_engine.tasks.generate_run_pdfs'
    assert kwargs['job_timeout'] == '15m'
    assert kwargs['result_ttl'] == 3600

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is True  # pending until generation actually succeeds
        assert run.pdf_batch_id
        assert kwargs['job_id'] == f'run-pdfs-{run.pdf_batch_id}'
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=run.pdf_batch_id).all()
        assert len(jobs) == Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).count() == len(CASES)
        assert {job.status for job in jobs} == {'queued'}
        assert {job.rq_job_id for job in jobs} == {'rq-approval-1'}


def test_retry_reuses_same_batch_and_never_creates_duplicate_jobs(approval_app):
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        original_job_ids = sorted(
            j.id for j in PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        )
        assert original_job_ids

    client = client_for(app, cid, uid)

    # 1) Redis still down: same batch, same rows, still pending.
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        response = client.post(f'/payroll/{rid}/retry-pdfs')
        assert response.status_code == 302
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        assert (
            sorted(j.id for j in PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all())
            == original_job_ids
        )

    # 2) Redis up, worker already has the batch active: no enqueue, no resets.
    active_queue = _fake_queue(active=True)
    with patch('payroll_engine.tasks._get_queue', return_value=active_queue):
        response = client.post(f'/payroll/{rid}/retry-pdfs')
        assert response.status_code == 302
        assert '/payroll/batch-pdf/' in response.headers['Location']
    active_queue.enqueue.assert_not_called()
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert (
            sorted(j.id for j in PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all())
            == original_job_ids
        )

    # 3) Redis is reachable and has no record of the committed batch. The
    # durable never-sent marker proves no send was ever attempted, so Retry
    # queues this same batch exactly once.
    queue = _fake_queue(active=False, enqueue_id='rq-retry-1')
    with patch('payroll_engine.tasks._get_queue', return_value=queue):
        response = client.post(f'/payroll/{rid}/retry-pdfs')
        assert response.status_code == 302
        assert f'/payroll/batch-pdf/{batch_id}/status?run_id={rid}' in response.headers['Location']
    queue.enqueue.assert_called_once()
    args, kwargs = queue.enqueue.call_args
    assert args == ('payroll_engine.tasks.generate_run_pdfs', batch_id, cid)
    assert kwargs['job_id'] == f'run-pdfs-{batch_id}'
    assert kwargs['job_timeout'] == '15m'
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in jobs) == original_job_ids
        assert {j.status for j in jobs} == {'queued'}
        assert {j.rq_job_id for j in jobs} == {'rq-retry-1'}

    # 4) Repeating the retry while the job is active still queues nothing new.
    again = _fake_queue(active=True)
    with patch('payroll_engine.tasks._get_queue', return_value=again):
        response = client.post(f'/payroll/{rid}/retry-pdfs')
        assert response.status_code == 302
    again.enqueue.assert_not_called()
    with app.app_context():
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in jobs) == original_job_ids
        assert {j.rq_job_id for j in jobs} == {'rq-retry-1'}


@pytest.mark.parametrize('marker', ['null', 'attempted-send'])
def test_ambiguous_missing_queue_record_queues_nothing_and_stays_pending(approval_app, marker):
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    upload_root = os.path.join(app.config['UPLOAD_FOLDER'], 'payslips', str(cid), str(rid))
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        run.status = 'completed'
        batch_id = run.pdf_batch_id
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).order_by(Payslip.id).all()
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        jobs_by_payslip = {job.payslip_id: job for job in jobs}
        for payslip in payslips[:-1]:
            payslip.pdf_status = 'generated'
            payslip.pdf_file_path = write_synthetic_pdf(
                os.path.join(upload_root, f'{payslip.id}.pdf'),
                f'Payslip {payslip.employee_id} Synthetic NET PAY',
            )
            jobs_by_payslip[payslip.id].status = 'generated'
        damaged = payslips[-1]
        damaged_path = os.path.join(upload_root, f'{damaged.id}.pdf')
        os.makedirs(upload_root, exist_ok=True)
        with open(damaged_path, 'wb') as handle:
            handle.write(b'%PDF-1.4 truncated synthetic')
        damaged.pdf_status = 'failed'
        damaged.pdf_file_path = damaged_path
        damaged_id = damaged.id
        jobs_by_payslip[damaged.id].status = 'queued'
        jobs_by_payslip[damaged.id].error_message = None
        # Older/uncertain batch whose job may have been sent: either a NULL
        # legacy marker or a deterministic RQ id left by a failed send attempt.
        for job in jobs:
            job.rq_job_id = None if marker == 'null' else f'run-pdfs-{batch_id}'
        job_statuses = {job.id: job.status for job in jobs}
        job_markers = {job.id: job.rq_job_id for job in jobs}
        original_job_ids = sorted(job.id for job in jobs)
        db.session.commit()

    client = client_for(app, cid, uid)
    missing_queue = _fake_queue(active=False)
    with (
        patch('payroll_engine.tasks._get_queue', return_value=missing_queue),
        patch('payroll_engine.pdf.generate_payslip') as generate,
    ):
        responses = [
            client.post(f'/payroll/{rid}/retry-pdfs'),
            client.get(f'/payroll/batch-pdf/{batch_id}/download'),
            client.get(f'/payroll/runs/{rid}/download'),
            client.get(f'/payslips/{damaged_id}/download'),
            client.post(f'/payroll/{rid}/retry-pdf/{damaged_id}'),
        ]
        assert all(response.status_code == 302 for response in responses)
        assert all('application/zip' not in response.headers.get('Content-Type', '') for response in responses)
        generate.assert_not_called()
        missing_queue.enqueue.assert_not_called()

        page = client.get(f'/payroll/batch-pdf/{batch_id}/status')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'cannot be verified' in html
    assert 'Pending' in html
    assert 'Needs retry' not in html
    assert f'/payroll/{rid}/retry-pdfs' not in html

    with app.app_context():
        db.session.expire_all()
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(job.id for job in jobs) == original_job_ids
        assert {job.id: job.status for job in jobs} == job_statuses
        assert {job.id: job.rq_job_id for job in jobs} == job_markers
        assert open(damaged_path, 'rb').read() == b'%PDF-1.4 truncated synthetic'


def test_failed_send_attempt_is_not_recorded_as_known_never_sent(approval_app):
    failed_attempt = MagicMock()
    failed_attempt.fetch_job.return_value = None
    failed_attempt.enqueue.side_effect = RuntimeError('synthetic enqueue failure')
    with patch('payroll_engine.tasks._get_queue', return_value=failed_attempt):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    failed_attempt.enqueue.assert_called_once()
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        assert run.pdf_pending is True
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert jobs
        # Once the send is attempted the positive never-sent marker is gone
        # and the rows carry the deterministic send id.
        assert {job.rq_job_id for job in jobs} == {f'run-pdfs-{batch_id}'}
        original_job_ids = sorted(job.id for job in jobs)
        original_statuses = {job.id: job.status for job in jobs}

    client = client_for(app, cid, uid)
    restored_missing = _fake_queue(active=False)
    with (
        patch('payroll_engine.tasks._get_queue', return_value=restored_missing),
        patch('payroll_engine.pdf.generate_payslip') as generate,
    ):
        response = client.post(f'/payroll/{rid}/retry-pdfs')
        assert response.status_code == 302
        generate.assert_not_called()
        restored_missing.enqueue.assert_not_called()
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(job.id for job in jobs) == original_job_ids
        assert {job.id: job.status for job in jobs} == original_statuses
        assert {job.rq_job_id for job in jobs} == {f'run-pdfs-{batch_id}'}


def test_worker_generation_clears_pending_only_after_every_payslip_succeeds(approval_app):
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, _uid, rid, _totals = approval_app, *_complete(approval_app)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        assert run.pdf_pending is True

    def fake_generate(emp_data, company, output_dir, file_key):
        return write_synthetic_pdf(os.path.join(output_dir, f'{file_key}.pdf'))

    with (
        patch('payroll_engine.create_app', return_value=app),
        patch('payroll_engine.pdf.generate_payslip', side_effect=fake_generate),
        patch('payroll_engine.tasks.note_job_success'),
        patch('payroll_engine.tasks.beat'),
    ):
        from payroll_engine.tasks import generate_run_pdfs

        generate_run_pdfs(batch_id)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is False
        assert run.pdf_batch_id is None
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert len(jobs) == len(CASES)
        assert {job.status for job in jobs} == {'generated'}
        assert all(
            Payslip.query.filter_by(id=job.payslip_id, company_id=cid).one().pdf_status == 'generated' for job in jobs
        )


def test_batch_timeout_propagates_leaves_pending_and_retry_reuses_rows(approval_app):
    from rq.timeouts import JobTimeoutException

    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        original_job_ids = sorted(
            j.id for j in PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        )

    with (
        patch('payroll_engine.create_app', return_value=app),
        patch(
            'payroll_engine.tasks._generate_payslip_pdf',
            side_effect=JobTimeoutException('synthetic timeout'),
        ),
    ):
        from payroll_engine.tasks import generate_run_pdfs

        with pytest.raises(JobTimeoutException):
            generate_run_pdfs(batch_id)

    # Timed-out work stays visible and pending so a retry can recover it.
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in jobs) == original_job_ids

    queue = _queue_with_job_status('failed')
    with patch('payroll_engine.tasks._get_queue', return_value=queue):
        response = client_for(app, cid, uid).post(f'/payroll/{rid}/retry-pdfs')
        assert response.status_code == 302
    assert queue.enqueue.call_count == 1
    assert queue.enqueue.call_args.kwargs['job_id'] == f'run-pdfs-{batch_id}'
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in jobs) == original_job_ids
        assert {j.status for j in jobs} == {'queued'}


def test_retry_never_replaces_started_or_unverifiable_live_batch(approval_app):
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        jobs = (
            PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id)
            .order_by(PayslipGenerationJob.id)
            .all()
        )
        original_job_ids = sorted(j.id for j in jobs)
        first, second = jobs[0], jobs[1]
        running_job_ids = {first.id, second.id}
        first.status = 'running'
        second.status = 'running'
        for job in (first, second):
            payslip = Payslip.query.filter_by(id=job.payslip_id, company_id=cid).one()
            payslip.pdf_status = 'generating'
        db.session.commit()

    client = client_for(app, cid, uid)

    # The queue reports the same job as started: keep pending, queue nothing,
    # and leave the running DB rows exactly as the worker owns them.
    started_queue = _queue_with_job_status('started')
    with patch('payroll_engine.tasks._get_queue', return_value=started_queue):
        response = client.post(f'/payroll/{rid}/retry-pdfs')
        assert response.status_code == 302
    started_queue.enqueue.assert_not_called()
    started_queue.fetch_job.return_value.delete.assert_not_called()
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in jobs) == original_job_ids
        statuses = {job.id: job.status for job in jobs}
        assert all(statuses[job_id] == 'running' for job_id in running_job_ids)
        assert {job.status for job in jobs if job.id not in running_job_ids} == {'queued'}
        for job in jobs:
            payslip = Payslip.query.filter_by(id=job.payslip_id, company_id=cid).one()
            if job.status == 'running':
                assert payslip.pdf_status == 'generating'

    # The queue state cannot be verified (Redis read error): preserve the
    # committed batch and running rows instead of starting a replacement.
    unreadable_queue = MagicMock()
    unreadable_queue.fetch_job.side_effect = RuntimeError('synthetic redis read failure')
    with patch('payroll_engine.tasks._get_queue', return_value=unreadable_queue):
        response = client.post(f'/payroll/{rid}/retry-pdfs')
        assert response.status_code == 302
    unreadable_queue.enqueue.assert_not_called()
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in jobs) == original_job_ids
        statuses = {job.id: job.status for job in jobs}
        assert all(statuses[job_id] == 'running' for job_id in running_job_ids)
        assert {job.status for job in jobs if job.id not in running_job_ids} == {'queued'}


def test_retry_after_queue_failed_reuses_same_batch_once(approval_app):
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        original_job_ids = sorted(j.id for j in jobs)
        for job in jobs:
            job.status = 'failed'
            job.error_message = 'interrupted'
            payslip = Payslip.query.filter_by(id=job.payslip_id, company_id=cid).one()
            payslip.pdf_status = 'failed'
        db.session.commit()

    failed_queue = _queue_with_job_status('failed')
    with patch('payroll_engine.tasks._get_queue', return_value=failed_queue):
        response = client_for(app, cid, uid).post(f'/payroll/{rid}/retry-pdfs')
        assert response.status_code == 302
        assert f'/payroll/batch-pdf/{batch_id}/status?run_id={rid}' in response.headers['Location']
    failed_queue.enqueue.assert_called_once()
    args, kwargs = failed_queue.enqueue.call_args
    assert args == ('payroll_engine.tasks.generate_run_pdfs', batch_id, cid)
    assert kwargs['job_id'] == f'run-pdfs-{batch_id}'
    failed_queue.fetch_job.return_value.delete.assert_called_once_with(remove_from_queue=True)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in jobs) == original_job_ids
        assert {job.status for job in jobs} == {'queued'}
        assert {job.error_message for job in jobs} == {None}
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert len(payslips) == len(CASES)
        assert {ps.pdf_status for ps in payslips} == {'not_generated'}


def test_progress_page_shows_retry_and_never_marks_failed_batch_complete(approval_app):
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        jobs = (
            PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id)
            .order_by(PayslipGenerationJob.id)
            .all()
        )
        for job in jobs[:-1]:
            job.status = 'generated'
        jobs[-1].status = 'failed'
        jobs[-1].error_message = 'interrupted'
        db.session.commit()

    client = client_for(app, cid, uid)
    failed_queue = _queue_with_job_status('failed')
    with patch('payroll_engine.tasks._get_queue', return_value=failed_queue):
        page = client.get(f'/payroll/batch-pdf/{batch_id}/status')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert f'/payroll/{rid}/retry-pdfs' in html
    assert 'Needs retry' in html
    assert 'Download ZIP' not in html
    assert 'location.reload' not in html

    payload = client.get(f'/payroll/batch-pdf/{batch_id}/status.json').get_json()
    assert payload['total'] == len(CASES)
    assert payload['generated'] == len(CASES) - 1
    assert payload['failed'] == 1
    assert payload['all_done'] is False

    unreadable = MagicMock()
    unreadable.fetch_job.side_effect = RuntimeError('synthetic redis read failure')
    with patch('payroll_engine.tasks._get_queue', return_value=unreadable):
        page = client.get(f'/payroll/batch-pdf/{batch_id}/status')
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert 'cannot be verified' in html
    assert 'Pending' in html
    assert 'Needs retry' not in html
    assert f'/payroll/{rid}/retry-pdfs' not in html
    assert 'Download ZIP' not in html
    assert 'location.reload' not in html


def test_download_routes_refuse_partial_zip_after_partial_generation(approval_app):
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    with app.app_context():
        batch_id = db.session.get(PayrollRun, rid).pdf_batch_id

    with (
        patch('payroll_engine.create_app', return_value=app),
        patch('payroll_engine.pdf.generate_payslip', side_effect=_fake_pdf_writer('SYN01')),
        patch('payroll_engine.tasks.note_job_success'),
        patch('payroll_engine.tasks.beat'),
    ):
        from payroll_engine.tasks import generate_run_pdfs

        generate_run_pdfs(batch_id)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sum(1 for job in jobs if job.status == 'generated') == len(CASES) - 1
        assert sum(1 for job in jobs if job.status == 'failed') == 1

    client = client_for(app, cid, uid)
    with (
        patch('payroll_engine.tasks._get_queue', return_value=None),
        patch('payroll_engine.pdf.generate_payslip', side_effect=RuntimeError('synthetic retry failure')),
    ):
        run_download = client.get(f'/payroll/runs/{rid}/download')
        batch_download = client.get(f'/payroll/batch-pdf/{batch_id}/download')

    assert run_download.status_code == 302
    assert batch_download.status_code == 302
    assert 'application/zip' not in run_download.headers.get('Content-Type', '')
    assert 'application/zip' not in batch_download.headers.get('Content-Type', '')
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        failed_jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id, status='failed').all()
        assert len(failed_jobs) == 1
        assert failed_jobs[0].error_message

    failed_queue = _queue_with_job_status('failed')
    with patch('payroll_engine.tasks._get_queue', return_value=failed_queue):
        page = client.get(f'/payroll/batch-pdf/{batch_id}/status')
    html = page.get_data(as_text=True)
    assert 'Download ZIP' not in html
    assert f'/payroll/{rid}/retry-pdfs' in html
    assert client.get(f'/payroll/batch-pdf/{batch_id}/status.json').get_json()['all_done'] is False


def test_download_routes_regenerate_all_missing_pdfs_after_upload_loss(approval_app):
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    with app.app_context():
        batch_id = db.session.get(PayrollRun, rid).pdf_batch_id

    with (
        patch('payroll_engine.create_app', return_value=app),
        patch('payroll_engine.pdf.generate_payslip', side_effect=_fake_pdf_writer()),
        patch('payroll_engine.tasks.note_job_success'),
        patch('payroll_engine.tasks.beat'),
    ):
        from payroll_engine.tasks import generate_run_pdfs

        generate_run_pdfs(batch_id)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is False
        for payslip in Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all():
            assert payslip.pdf_status == 'generated'
            assert os.path.exists(payslip.pdf_file_path)
            os.unlink(payslip.pdf_file_path)

    client = client_for(app, cid, uid)
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        batch_download = client.get(f'/payroll/batch-pdf/{batch_id}/download')
    assert batch_download.status_code == 200
    assert batch_download.mimetype == 'application/zip'
    with zipfile.ZipFile(io.BytesIO(batch_download.data)) as archive:
        names = archive.namelist()
        assert len(names) == len(CASES)
        for name in names:
            assert archive.read(name).startswith(b'%PDF-')

    with app.app_context():
        for payslip in Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all():
            os.unlink(payslip.pdf_file_path)

    with patch('payroll_engine.tasks._get_queue', return_value=None):
        run_download = client.get(f'/payroll/runs/{rid}/download')
    assert run_download.status_code == 200
    assert run_download.mimetype == 'application/zip'
    with zipfile.ZipFile(io.BytesIO(run_download.data)) as archive:
        names = archive.namelist()
        assert len(names) == len(CASES)
        for name in names:
            assert archive.read(name).startswith(b'%PDF-')


# ─── Status endpoint, no-JS page and JSON outcomes ───


def _archive_pdfs_are_readable(response):
    from payroll_engine.pdf import pdf_bytes_are_readable

    assert response.status_code == 200
    assert response.mimetype == 'application/zip'
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        names = archive.namelist()
        assert len(names) == len(CASES)
        assert len(set(names)) == len(CASES)
        for name in names:
            assert name.endswith('.pdf')
            assert pdf_bytes_are_readable(archive.read(name)), name
    return names


def test_both_zip_downloads_return_all_ten_readable_pdfs_when_one_needs_retry(approval_app):
    from payroll_engine.pdf import pdf_file_is_readable

    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    upload_root = os.path.join(app.config['UPLOAD_FOLDER'], 'payslips', str(cid), str(rid))
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).order_by(Payslip.id).all()
        jobs = (
            PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id)
            .order_by(PayslipGenerationJob.id)
            .all()
        )
        assert len(payslips) == len(jobs) == len(CASES)
        jobs_by_payslip = {job.payslip_id: job for job in jobs}
        for payslip in payslips[:-1]:
            payslip.pdf_status = 'generated'
            payslip.pdf_file_path = write_synthetic_pdf(
                os.path.join(upload_root, f'{payslip.id}.pdf'),
                f'Payslip {payslip.employee_id} Synthetic NET PAY',
            )
            jobs_by_payslip[payslip.id].status = 'generated'
        damaged = payslips[-1]
        damaged_path = os.path.join(upload_root, f'{damaged.id}.pdf')
        os.makedirs(upload_root, exist_ok=True)
        with open(damaged_path, 'wb') as handle:
            handle.write(b'%PDF-1.4 truncated synthetic')
        damaged.pdf_status = 'failed'
        damaged.pdf_file_path = damaged_path
        jobs_by_payslip[damaged.id].status = 'failed'
        jobs_by_payslip[damaged.id].error_message = 'interrupted'
        damaged_id = damaged.id
        # Batch job rows cover only the outstanding retry payslip.
        for payslip in payslips[:-1]:
            db.session.delete(jobs_by_payslip[payslip.id])
        db.session.commit()

    generated_calls = []

    def fake_generate(emp_data, company=None, output_dir=None, file_key=None):
        generated_calls.append(emp_data.get('id'))
        return write_synthetic_pdf(
            os.path.join(output_dir, f'{file_key}.pdf'),
            f'Payslip {emp_data.get("id")} Synthetic NET PAY',
        )

    client = client_for(app, cid, uid)
    failed_queue = _queue_with_job_status('failed')
    with (
        patch('payroll_engine.tasks._get_queue', return_value=failed_queue),
        patch('payroll_engine.pdf.generate_payslip', side_effect=fake_generate),
    ):
        batch_download = client.get(f'/payroll/batch-pdf/{batch_id}/download')
    _archive_pdfs_are_readable(batch_download)
    assert len(generated_calls) == 1
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id is None
        assert run.pdf_pending is False
        damaged = db.session.get(Payslip, damaged_id)
        assert pdf_file_is_readable(damaged.pdf_file_path)
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert [job.status for job in jobs] == ['generated']

    # Run download: one readable cached PDF vanished; regenerate only it.
    with app.app_context():
        victim = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).order_by(Payslip.id).first()
        victim_path = victim.pdf_file_path
        os.unlink(victim_path)

    generated_calls.clear()
    with (
        patch('payroll_engine.tasks._get_queue', return_value=None),
        patch('payroll_engine.pdf.generate_payslip', side_effect=fake_generate),
    ):
        run_download = client.get(f'/payroll/runs/{rid}/download')
    _archive_pdfs_are_readable(run_download)
    assert len(generated_calls) == 1
    with app.app_context():
        assert pdf_file_is_readable(victim_path)


def test_damaged_pdf_bytes_do_not_pass_as_readable(tmp_path):
    from helpers import synthetic_pdf_bytes

    from payroll_engine.pdf import pdf_bytes_are_readable, pdf_file_is_readable

    valid = synthetic_pdf_bytes('Payslip Damaged Synthetic NET PAY')
    assert pdf_bytes_are_readable(valid)
    damaged_variants = [
        b'%PDF-1.4 test',
        valid[: len(valid) // 2],
        valid.replace(b'%%EOF', b''),
        valid.replace(b'startxref', b'startxxxx'),
        valid[:-1] + b'X',
    ]
    for raw in damaged_variants:
        assert not pdf_bytes_are_readable(raw)
    path = tmp_path / 'damaged.pdf'
    path.write_bytes(valid[: len(valid) // 2])
    assert not pdf_file_is_readable(str(path))


def test_downloads_and_retries_never_start_generation_while_queue_is_unverifiable(approval_app):
    with patch('payroll_engine.tasks._get_queue', return_value=None):
        app, cid, uid, rid, _totals = approval_app, *_complete(approval_app)

    upload_root = os.path.join(app.config['UPLOAD_FOLDER'], 'payslips', str(cid), str(rid))
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        # Single-payslip retry only applies to an approved (completed) run.
        run.status = 'completed'
        batch_id = run.pdf_batch_id
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).order_by(Payslip.id).all()
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        jobs_by_payslip = {job.payslip_id: job for job in jobs}
        for payslip in payslips[:-1]:
            payslip.pdf_status = 'generated'
            payslip.pdf_file_path = write_synthetic_pdf(
                os.path.join(upload_root, f'{payslip.id}.pdf'),
                f'Payslip {payslip.employee_id} Synthetic NET PAY',
            )
            jobs_by_payslip[payslip.id].status = 'generated'
        damaged = payslips[-1]
        damaged_path = os.path.join(upload_root, f'{damaged.id}.pdf')
        os.makedirs(upload_root, exist_ok=True)
        with open(damaged_path, 'wb') as handle:
            handle.write(b'%PDF-1.4 truncated synthetic')
        damaged.pdf_status = 'failed'
        damaged.pdf_file_path = damaged_path
        jobs_by_payslip[damaged.id].status = 'queued'
        jobs_by_payslip[damaged.id].error_message = None
        damaged_id = damaged.id
        job_statuses = {job.id: job.status for job in jobs}
        db.session.commit()

    unreadable_queue = MagicMock()
    unreadable_queue.fetch_job.side_effect = RuntimeError('synthetic queue read failure')
    client = client_for(app, cid, uid)
    queue_cases = [
        ('redis-none', lambda: None),
        ('active', lambda: _fake_queue(active=True)),
        ('unknown', lambda: _queue_with_job_status('bogus-status')),
        ('read-error', lambda: unreadable_queue),
    ]
    for label, queue_factory in queue_cases:
        queue = queue_factory()
        with (
            patch('payroll_engine.tasks._get_queue', return_value=queue),
            patch('payroll_engine.pdf.generate_payslip') as generate,
        ):
            responses = [
                client.get(f'/payroll/batch-pdf/{batch_id}/download'),
                client.get(f'/payroll/runs/{rid}/download'),
                client.get(f'/payslips/{damaged_id}/download'),
                client.post(f'/payroll/{rid}/retry-pdfs'),
                client.post(f'/payroll/{rid}/retry-pdf/{damaged_id}'),
            ]
            assert all(response.status_code == 302 for response in responses), label
            assert all('application/zip' not in response.headers.get('Content-Type', '') for response in responses), (
                label
            )
            generate.assert_not_called()
            if queue is not None:
                queue.enqueue.assert_not_called()
        with app.app_context():
            db.session.expire_all()
            run = db.session.get(PayrollRun, rid)
            assert run.pdf_batch_id == batch_id, label
            assert run.pdf_pending is True, label
            jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
            assert {job.id: job.status for job in jobs} == job_statuses, label
            assert open(damaged_path, 'rb').read() == b'%PDF-1.4 truncated synthetic', label


def test_status_endpoint_returns_only_status_and_approved_at(approval_app):
    cid, uid = _basic_company(approval_app)
    rid = _completed_run_without_payslips(approval_app, cid, uid, status='locked')
    client = client_for(approval_app, cid, uid)

    response = client.get(f'/payroll/{rid}/status')

    assert response.status_code == 200
    data = response.get_json()
    assert set(data) == {'status', 'approved_at'}
    assert data['status'] == 'locked'
    assert data['approved_at']
    # Naive DB timestamps are returned as UTC so the browser shows local time.
    assert data['approved_at'].endswith('Z')


def test_status_endpoint_requires_login_and_owner_or_accountant(approval_app):
    cid, uid = _basic_company(approval_app)
    rid = _completed_run_without_payslips(approval_app, cid, uid)

    assert approval_app.test_client().get(f'/payroll/{rid}/status').status_code == 302

    with approval_app.app_context():
        employee = User(
            company_id=cid,
            email='employee-same@example.invalid',
            role='employee',
            password_hash='synthetic-unused-hash',
        )
        db.session.add(employee)
        db.session.flush()
        db.session.add(UserCompany(user_id=employee.id, company_id=cid, role='employee'))
        accountant = User(
            company_id=cid,
            email='accountant-same@example.invalid',
            role='accountant',
            password_hash='synthetic-unused-hash',
        )
        db.session.add(accountant)
        db.session.flush()
        db.session.add(UserCompany(user_id=accountant.id, company_id=cid, role='accountant'))
        db.session.commit()
        employee_user_id = employee.id
        accountant_user_id = accountant.id

    assert client_for(approval_app, cid, employee_user_id).get(f'/payroll/{rid}/status').status_code == 403
    accountant_response = client_for(approval_app, cid, accountant_user_id).get(f'/payroll/{rid}/status')
    assert accountant_response.status_code == 200
    assert set(accountant_response.get_json()) == {'status', 'approved_at'}


def test_status_endpoint_is_company_scoped(approval_app):
    cid, uid = _basic_company(approval_app)
    rid = _completed_run_without_payslips(approval_app, cid, uid)
    other_cid, other_uid = _second_company_user(approval_app)

    response = client_for(approval_app, other_cid, other_uid).get(f'/payroll/{rid}/status')

    assert response.status_code == 404


def test_approved_confirm_page_shows_outcome_without_the_form(approval_app):
    cid, uid = _basic_company(approval_app)
    rid = _completed_run_without_payslips(approval_app, cid, uid)

    response = client_for(approval_app, cid, uid).get(f'/payroll/{rid}/confirm')

    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'This run is already approved.' in html
    assert f'/payroll/runs/{rid}' in html
    assert 'id="approve-form"' not in html


def test_approval_json_reports_known_failure_then_success(approval_app, monkeypatch):
    app, cid, uid, rid, approval, _employees = approval_app, *_review_month(approval_app)

    approval = dict(approval)
    key = approval['idempotency_key']
    client = client_for(app, cid, uid)

    # Known pre-commit failure: the service rolled back and the route says so.
    from payroll_engine.services import payroll_service

    original_audit = payroll_service.create_audit_log

    def failing_audit(*args, **kwargs):
        action = args[2] if len(args) > 2 else kwargs.get('action')
        if action == 'payroll_run_completed':
            raise RuntimeError('synthetic pre-commit failure')
        return original_audit(*args, **kwargs)

    monkeypatch.setattr(payroll_service, 'create_audit_log', failing_audit)
    with patch('payroll_engine.webhooks.fire_webhook'):
        response = client.post(
            '/payroll/approve',
            data=approval,
            headers={'X-Approval-Outcome': 'json', 'Idempotency-Key': key},
        )
        assert response.status_code == 500
        payload = response.get_json()
        assert payload['ok'] is False
        assert payload['outcome'] == 'failed'
        assert 'message' in payload

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.status == 'pending_approval'
        assert Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).count() == 0
        from payroll_engine.models import ApprovalIdempotency

        assert ApprovalIdempotency.query.filter_by(company_id=cid, payroll_run_id=rid).count() == 0

    # Same key after the transient failure succeeds.
    monkeypatch.setattr(payroll_service, 'create_audit_log', original_audit)
    with patch('payroll_engine.tasks._get_queue', return_value=None), patch('payroll_engine.webhooks.fire_webhook'):
        response = client.post(
            '/payroll/approve',
            data=approval,
            headers={'X-Approval-Outcome': 'json', 'Idempotency-Key': key},
        )
        assert response.status_code == 200
        payload = response.get_json()
        assert payload['ok'] is True
        assert payload['outcome'] == 'approved'
        assert payload['run_id'] == rid
        assert payload['redirect_url'] == f'/payroll/runs/{rid}'

    # A retry with the same idempotency key is an explicit approved replay.
    with patch('payroll_engine.webhooks.fire_webhook'):
        replay = client.post(
            '/payroll/approve',
            data=approval,
            headers={'X-Approval-Outcome': 'json', 'Idempotency-Key': key},
        )
        assert replay.status_code == 200
        replay_payload = replay.get_json()
        assert replay_payload['ok'] is True
        assert replay_payload['outcome'] == 'approved'
        assert replay_payload['replay'] is True

    with app.app_context():
        assert db.session.get(PayrollRun, rid).status == 'completed'


def test_approval_emits_timing_logs_with_run_id(approval_app, caplog):
    with (
        caplog.at_level(logging.INFO, logger='payroll_engine'),
        patch('payroll_engine.tasks._get_queue', return_value=None),
    ):
        _app, _cid, _uid, rid, _totals = approval_app, *_complete(approval_app)

    text = caplog.text
    for step in ('password_check', 'process_payroll', 'notify_thread_spawn', 'enqueue_batch'):
        assert f'approval_step run_id={rid} step={step}' in text
    assert 'duration_ms=' in text


# ─── Notifications: opt-in, single path, isolation, redacted logs ───


def test_salary_notifications_are_off_by_default_and_log_only_counts(approval_app, caplog):
    cid, _uid = _basic_company(approval_app)

    with approval_app.app_context():
        company = db.session.get(Company, cid)
        assert company.salary_notifications_enabled is False

        employees = [
            {'employee_id': 'SYN01', 'name': 'Invented QA Person 01', 'phone': '0911000001', 'net': 1000},
            {'employee_id': 'SYN02', 'name': 'Invented QA Person 02', 'phone': '0911000002', 'net': 2000},
        ]
        with (
            caplog.at_level(logging.INFO, logger='payroll_engine.notifications'),
            patch('payroll_engine.notifications.send_whatsapp', return_value=True) as send,
        ):
            from payroll_engine.notifications import notify_payroll_approved

            notify_payroll_approved(cid, employees, 'PR-TEST-161', synchronous=True, run_id=7)
            send.assert_not_called()

        assert 'salary_notification DISABLED' in caplog.text
        assert 'employee_count=2' in caplog.text
        assert '0911000001' not in caplog.text
        assert 'Invented QA Person' not in caplog.text


def test_opt_in_approval_sends_exactly_once_per_employee_after_commit(approval_app, caplog):
    import payroll_engine.notifications as notif_mod

    app, cid, uid, rid, approval, employees = approval_app, *_review_month(approval_app)

    with app.app_context():
        company = db.session.get(Company, cid)
        company.salary_notifications_enabled = True
        for index, emp_id in enumerate(employees, 1):
            emp = db.session.get(Employee, emp_id)
            emp.phone = f'09110000{index:02d}'
        db.session.commit()
        phones = [f'09110000{index:02d}' for index in range(1, len(employees) + 1)]

    seen_statuses = []
    response = MagicMock()
    response.status_code = 200

    def provider_post(url, **kwargs):
        with app.app_context():
            seen_statuses.append(db.session.get(PayrollRun, rid).status)
        return response

    original_enabled = notif_mod.WHATSAPP_ENABLED
    notif_mod.WHATSAPP_ENABLED = True
    try:
        with (
            caplog.at_level(logging.INFO, logger='payroll_engine'),
            patch('payroll_engine.tasks._get_queue', return_value=None),
            patch('payroll_engine.webhooks.fire_webhook'),
            patch('requests.post', side_effect=provider_post) as post,
        ):
            result = _approve(app, cid, uid, approval)
    finally:
        notif_mod.WHATSAPP_ENABLED = original_enabled

    assert result.status_code == 302
    # One provider call per employee, sent only after the approval committed.
    assert post.call_count == len(CASES)
    assert set(seen_statuses) == {'completed'}
    sent_tos = sorted(call.kwargs['json']['to'] for call in post.call_args_list)
    assert sent_tos == sorted('251' + phone[1:] for phone in phones)
    assert 'salary_notification SENT' in caplog.text
    assert 'salary_notification SUMMARY' in caplog.text
    assert f'run_id={rid}' in caplog.text
    assert 'sent=10' in caplog.text
    for phone in phones:
        assert phone not in caplog.text
        assert phone[1:] not in caplog.text
    assert 'Invented QA Person' not in caplog.text

    with app.app_context():
        assert db.session.get(PayrollRun, rid).status == 'completed'


def test_legacy_service_never_sends_employee_whatsapp(approval_app):
    app, cid, uid, rid, _approval, employees = approval_app, *_review_month(approval_app)

    with app.app_context():
        company = db.session.get(Company, cid)
        company.salary_notifications_enabled = True
        for index, emp_id in enumerate(employees, 1):
            db.session.get(Employee, emp_id).phone = f'09110000{index:02d}'
        db.session.commit()
        run = db.session.get(PayrollRun, rid)
        from payroll_engine.services.payroll_service import process_payroll

        with (
            patch('payroll_engine.notifications.send_whatsapp', return_value=True) as send,
            patch('payroll_engine.webhooks.fire_webhook'),
            patch('payroll_engine.notifications.create_in_app_notification'),
        ):
            result = process_payroll(
                run=run,
                company_id=cid,
                user_id=uid,
                user_email='synthetic-owner@example.invalid',
                request_ip='127.0.0.1',
                salary_credentials={'password': PASSWORD},
            )
        assert result.success is True
        send.assert_not_called()
        assert db.session.get(PayrollRun, rid).pdf_pending is True


def test_notification_delivery_exception_does_not_fail_approval(approval_app):
    app, cid, uid, rid, approval, _employees = approval_app, *_review_month(approval_app)

    with app.app_context():
        company = db.session.get(Company, cid)
        company.salary_notifications_enabled = True
        emp = Employee.query.filter_by(company_id=cid).first()
        emp.phone = '0911000001'
        db.session.commit()

    with (
        patch('payroll_engine.tasks._get_queue', return_value=None),
        patch('payroll_engine.webhooks.fire_webhook'),
        patch('payroll_engine.notifications.send_whatsapp', side_effect=RuntimeError('synthetic provider exploded')),
    ):
        result = _approve(app, cid, uid, approval)

    assert result.status_code == 302
    with app.app_context():
        assert db.session.get(PayrollRun, rid).status == 'completed'


def test_notification_start_failure_is_isolated_and_logged(approval_app, caplog):
    import payroll_engine.notifications as notif_mod

    app = approval_app
    cid, _uid = _basic_company(app)
    with app.app_context():
        # Simulate production thread start failing; approval must not raise.
        was_testing = app.config.get('TESTING')
        app.config['TESTING'] = False

        def broken_thread(*args, **kwargs):
            raise RuntimeError('synthetic thread start failure for 0911000001 Invented QA Person 01')

        with (
            caplog.at_level(logging.INFO, logger='payroll_engine.notifications'),
            patch.object(notif_mod.threading, 'Thread', side_effect=broken_thread),
        ):
            notif_mod.notify_payroll_approved(
                cid,
                [{'employee_id': 'SYN01', 'name': 'Invented QA Person 01', 'phone': '0911000001', 'net': 1000}],
                'PR-TEST-161',
                run_id=9,
            )
        app.config['TESTING'] = was_testing

    assert 'START_FAILED' in caplog.text
    assert 'error_type=RuntimeError' in caplog.text
    assert '0911000001' not in caplog.text
    assert 'Invented QA Person' not in caplog.text
    assert 'synthetic thread start failure' not in caplog.text


def test_whatsapp_failure_and_exception_logs_redact_payloads(approval_app, caplog):
    import payroll_engine.notifications as notif_mod

    app = approval_app
    cid, _uid = _basic_company(app, salary_notifications_enabled=True)
    original_enabled = notif_mod.WHATSAPP_ENABLED
    notif_mod.WHATSAPP_ENABLED = True
    sensitive_body = 'SENSITIVE_PROVIDER_BODY phone=0911222333 name=Hidden Synthetic Person'
    try:
        with (
            app.app_context(),
            caplog.at_level(logging.INFO, logger='payroll_engine'),
            patch('requests.post') as post,
        ):
            failed_resp = MagicMock()
            failed_resp.status_code = 400
            failed_resp.text = sensitive_body
            failed_resp.json.return_value = {'error': sensitive_body}
            post.return_value = failed_resp
            from payroll_engine.notifications import notify_payroll_approved

            notify_payroll_approved(
                cid,
                [{'employee_id': 'SYN01', 'name': 'Hidden Synthetic Person', 'phone': '0911222333', 'net': 1000}],
                'PR-TEST-161',
                synchronous=True,
                run_id=11,
            )
            assert 'WhatsApp FAILED' in caplog.text
            assert 'salary_notification FAILED' in caplog.text
            assert sensitive_body not in caplog.text
            assert '0911222333' not in caplog.text
            assert 'Hidden Synthetic Person' not in caplog.text

            caplog.clear()
            post.side_effect = RuntimeError(sensitive_body)
            notify_payroll_approved(
                cid,
                [{'employee_id': 'SYN01', 'name': 'Hidden Synthetic Person', 'phone': '0911222333', 'net': 1000}],
                'PR-TEST-161',
                synchronous=True,
                run_id=12,
            )
            assert 'WhatsApp EXCEPTION' in caplog.text
            assert 'error_type=RuntimeError' in caplog.text
            assert 'salary_notification FAILED' in caplog.text
            assert sensitive_body not in caplog.text
            assert '0911222333' not in caplog.text
            assert 'Hidden Synthetic Person' not in caplog.text

            # A delivery helper that raises is caught per employee and logged
            # as EXCEPTION with IDs/type only.
            caplog.clear()
            with patch('payroll_engine.notifications.send_whatsapp', side_effect=RuntimeError(sensitive_body)):
                notify_payroll_approved(
                    cid,
                    [
                        {
                            'employee_id': 'SYN01',
                            'name': 'Hidden Synthetic Person',
                            'phone': '0911222333',
                            'net': 1000,
                        }
                    ],
                    'PR-TEST-161',
                    synchronous=True,
                    run_id=13,
                )
            assert 'salary_notification EXCEPTION' in caplog.text
            assert 'error_type=RuntimeError' in caplog.text
            assert sensitive_body not in caplog.text
            assert '0911222333' not in caplog.text
            assert 'Hidden Synthetic Person' not in caplog.text
    finally:
        notif_mod.WHATSAPP_ENABLED = original_enabled
