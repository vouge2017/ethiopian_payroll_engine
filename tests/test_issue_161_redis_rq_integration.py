"""Issue #161 real Redis + RQ worker proof (opt-in, disposable Redis only).

Run with:
    ISSUE161_REDIS_URL=redis://127.0.0.1:6399/0 python -m pytest \
        tests/test_issue_161_redis_rq_integration.py -q

Proves with a real redis-server and RQ SimpleWorker:
- the enqueued batch job is visible in Redis and the database batch rows are
  committed before the RQ job exists
- worker execution transitions job rows queued -> running -> generated
- repeated retries while queued never create duplicate RQ jobs or job rows
- an RQ job timeout propagates (not swallowed), leaves the batch pending, and
  a retry reuses the same batch and job rows and completes
"""

import os
import threading
import time

import pytest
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
from payroll_engine.models import PayrollRun, Payslip, PayslipGenerationJob


def _redis_url():
    return os.environ.get('ISSUE161_REDIS_URL') or os.environ.get('PROOF_REDIS_URL')


@pytest.fixture
def proof_app(monkeypatch, tmp_path):
    url = _redis_url()
    if not url:
        pytest.skip('Requires ISSUE161_REDIS_URL pointing at a disposable Redis')

    import redis

    import config
    import payroll_engine.tasks as tasks

    db_path = tmp_path / 'issue161-proof.db'
    upload_dir = tmp_path / 'uploads'
    upload_dir.mkdir()
    uri = f'sqlite:///{db_path.as_posix()}'
    monkeypatch.setenv('FLASK_ENV', 'testing')
    monkeypatch.setenv('UPLOAD_FOLDER', str(upload_dir))
    monkeypatch.setenv('REDIS_URL', url)
    monkeypatch.setattr(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI', uri)
    monkeypatch.setattr(tasks, '_rq_queue', None)

    conn = redis.from_url(url)
    conn.flushdb()
    app = make_app(uri, upload_dir)
    yield app, uri, upload_dir, conn
    with app.app_context():
        db.session.remove()
        db.engine.dispose()
    tasks._rq_queue = None
    conn.flushdb()


def _review_month(app):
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
        __import__('unittest.mock', fromlist=['patch']).patch('payroll_engine.services.worksheet.date', MonthDate),
        __import__('unittest.mock', fromlist=['patch']).patch('payroll_engine.payroll_bp.date', MonthDate),
    ):
        assert client.post('/payroll/spreadsheet', data=data).status_code == 302
        assert client.post('/payroll/spreadsheet/review', data={'period_start': PERIOD.isoformat()}).status_code == 302
        with app.app_context():
            run_id = PayrollRun.query.filter_by(company_id=company_id, source='spreadsheet').one().id
        assert client.post(f'/payroll/runs/{run_id}/submit').status_code == 302
        confirmation = client.get(f'/payroll/{run_id}/confirm')
        inputs = Inputs(confirmation.get_data(as_text=True)).values
        approval = {key: inputs[key] for key in ('run_id', 'run_version', 'idempotency_key')}
        approval['password'] = PASSWORD
    return client, company_id, user_id, run_id, approval


def _approve(app, client, company_id, approval):
    approval = dict(approval)
    with __import__('unittest.mock', fromlist=['patch']).patch('payroll_engine.webhooks.fire_webhook'):
        response = client.post(
            '/payroll/approve',
            data=approval,
            headers={'X-Approval-Outcome': 'json', 'Idempotency-Key': approval['idempotency_key']},
        )
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()['outcome'] == 'approved'
    return response


def _fake_fast_generate(*args, **kwargs):
    emp_data = args[0]
    output_dir = kwargs['output_dir']
    file_key = kwargs['file_key']
    os.makedirs(output_dir, exist_ok=True)
    path = os.path.join(output_dir, f'{file_key}.pdf')
    with open(path, 'wb') as handle:
        handle.write(b'%PDF-1.4 synthetic ' + str(emp_data.get('id')).encode())
    return path


def test_real_redis_worker_visibility_repeated_retries_and_no_duplicates(proof_app, monkeypatch):
    from unittest.mock import patch

    from rq import Queue, SimpleWorker

    import payroll_engine.pdf as pdf_module

    app, _uri, _upload, conn = proof_app
    client, cid, _uid, rid, approval = _review_month(app)

    with patch('payroll_engine.webhooks.fire_webhook'):
        response = client.post(
            '/payroll/approve',
            data=approval,
            headers={'X-Approval-Outcome': 'json', 'Idempotency-Key': approval['idempotency_key']},
        )
    assert response.status_code == 200
    assert response.get_json()['outcome'] == 'approved'

    queue = Queue('pdf_generation', connection=conn)
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        assert run.pdf_pending is True
        assert batch_id
        rq_job_id = f'run-pdfs-{batch_id}'
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert len(jobs) == len(CASES)
        assert {j.status for j in jobs} == {'queued'}
        original_job_ids = sorted(j.id for j in jobs)

    # The RQ job is visible in Redis with the deterministic batch id.
    rq_job = queue.fetch_job(rq_job_id)
    assert rq_job is not None
    assert rq_job.id == rq_job_id
    assert str(rq_job.get_status(refresh=True)) in ('JobStatus.QUEUED', 'queued')
    assert len(queue) == 1

    # Repeated retries while the batch is queued are no-ops: no duplicate RQ
    # jobs and no duplicate database job rows.
    for _ in range(3):
        retry = client.post(f'/payroll/{rid}/retry-pdfs')
        assert retry.status_code == 302
    assert len(queue) == 1
    assert queue.fetch_job(rq_job_id) is not None
    with app.app_context():
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in jobs) == original_job_ids
        assert {j.status for j in jobs} == {'queued'}
        assert db.session.get(PayrollRun, rid).pdf_pending is True

    # Worker visibility: pause inside the first PDF generation while a monitor
    # thread observes the RQ job started plus the first database row running.
    started = threading.Event()

    def slow_first_generate(*args, **kwargs):
        started.set()
        time.sleep(1.5)
        return _fake_fast_generate(*args, **kwargs)

    monkeypatch.setattr(pdf_module, 'generate_payslip', slow_first_generate)
    worker = SimpleWorker([queue], connection=conn)
    observations = {'running_db': False, 'running_rq': False, 'pending_while_running': False}
    monitor_errors = []
    stop_monitor = threading.Event()

    def monitor():
        try:
            while not stop_monitor.is_set():
                with app.app_context():
                    rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
                    statuses = {j.status for j in rows}
                    run = db.session.get(PayrollRun, rid)
                    if 'running' in statuses:
                        observations['running_db'] = True
                        observations['pending_while_running'] = bool(run.pdf_pending)
                        status = rq_job.get_status(refresh=True)
                        status = getattr(status, 'value', status)
                        if str(status).lower() in ('started', 'busy'):
                            observations['running_rq'] = True
                time.sleep(0.02)
        except Exception as exc:  # pragma: no cover - proof failure path
            monitor_errors.append(repr(exc))

    monitor_thread = threading.Thread(target=monitor, daemon=True)
    monitor_thread.start()
    try:
        worked = worker.work(burst=True)
        assert started.is_set(), 'worker did not start the batch job'
        assert worked is True
    finally:
        stop_monitor.set()
        monitor_thread.join(timeout=10)
    assert not monitor_errors, monitor_errors
    assert observations['running_db'], 'worker transition to running was not visible in the database'
    assert observations['pending_while_running'], 'pdf_pending cleared before generation completed'
    assert observations['running_rq'], 'RQ job was not visibly started while running'

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is False
        assert run.pdf_batch_id is None
        jobs = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in jobs) == original_job_ids
        assert {j.status for j in jobs} == {'generated'}
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert len(payslips) == len(CASES)
        assert {ps.pdf_status for ps in payslips} == {'generated'}
    finished = queue.fetch_job(rq_job_id)
    assert finished is not None
    assert 'finished' in str(finished.get_status(refresh=True)).lower()
    assert len(queue) == 0


def test_real_redis_rq_timeout_propagates_and_retry_reuses_batch(proof_app, monkeypatch):
    from unittest.mock import patch

    from rq import Queue, SimpleWorker

    import payroll_engine.pdf as pdf_module
    import payroll_engine.tasks as tasks

    app, _uri, _upload, conn = proof_app
    client, cid, _uid, rid, approval = _review_month(app)

    monkeypatch.setattr(tasks, 'PDF_JOB_TIMEOUT', '1s')
    with patch('payroll_engine.webhooks.fire_webhook'):
        response = client.post(
            '/payroll/approve',
            data=approval,
            headers={'X-Approval-Outcome': 'json', 'Idempotency-Key': approval['idempotency_key']},
        )
    assert response.status_code == 200

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        rq_job_id = f'run-pdfs-{batch_id}'
        original_job_ids = sorted(
            j.id for j in PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        )
    queue = Queue('pdf_generation', connection=conn)
    rq_job = queue.fetch_job(rq_job_id)
    assert rq_job.timeout == 1

    def slow_generate(*args, **kwargs):
        time.sleep(5)
        return _fake_fast_generate(*args, **kwargs)

    monkeypatch.setattr(pdf_module, 'generate_payslip', slow_generate)
    worker = SimpleWorker([queue], connection=conn)
    worker.work(burst=True)

    failed = queue.fetch_job(rq_job_id)
    failed.refresh()
    failed_status = str(failed.get_status(refresh=True)).lower()
    assert 'failed' in failed_status, failed_status
    exc_info = failed.exc_info or ''
    assert 'JobTimeoutException' in exc_info, exc_info[:500]

    # Timeout leaves the committed batch pending and recoverable.
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is True
        assert run.pdf_batch_id == batch_id
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in rows) == original_job_ids

    # Retry twice while queued: still one RQ job, same batch, same rows.
    monkeypatch.setattr(tasks, 'PDF_JOB_TIMEOUT', '15m')
    for _ in range(2):
        retry = client.post(f'/payroll/{rid}/retry-pdfs')
        assert retry.status_code == 302
    assert len(queue) == 1
    retried = queue.fetch_job(rq_job_id)
    assert retried is not None
    assert str(retried.get_status(refresh=True)).lower().endswith('queued')
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in rows) == original_job_ids
        assert {j.status for j in rows} == {'queued'}

    monkeypatch.setattr(pdf_module, 'generate_payslip', _fake_fast_generate)
    worker.work(burst=True)
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is False
        assert run.pdf_batch_id is None
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(j.id for j in rows) == original_job_ids
        assert {j.status for j in rows} == {'generated'}
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert {ps.pdf_status for ps in payslips} == {'generated'}
    assert len(queue) == 0
