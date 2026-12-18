"""Issue #161 real Redis + RQ worker proof (opt-in, disposable services only).

Run with:
    TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/issue161_test \
    ISSUE161_REDIS_URL=redis://127.0.0.1:6399/0 python -m pytest \
        tests/test_issue_161_redis_rq_integration.py -q

Proves with a real redis-server and RQ SimpleWorker (and a disposable
PostgreSQL database when TEST_DATABASE_URL is set):
- the enqueued batch job is visible in Redis and the database batch rows are
  committed before the RQ job exists
- worker execution transitions job rows queued -> running -> generated
- repeated retries while queued never create duplicate RQ jobs or job rows
- two overlapping retries serialize to one active batch, one RQ job and one
  set of generated PDFs
- an RQ job timeout propagates (not swallowed), leaves the batch pending, and
  a retry reuses the same batch and job rows and completes
"""

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
from uuid import uuid4

import pytest
import sqlalchemy as sa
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


def _postgres_url():
    url = os.environ.get('TEST_DATABASE_URL', '')
    return url if url.startswith('postgresql') else ''


@pytest.fixture
def proof_app(monkeypatch, tmp_path):
    url = _redis_url()
    if not url:
        pytest.skip('Requires ISSUE161_REDIS_URL pointing at a disposable Redis')

    import redis

    import config
    import payroll_engine.tasks as tasks

    upload_dir = tmp_path / 'uploads'
    upload_dir.mkdir()
    pg_url = _postgres_url()
    admin_engine = None
    pg_name = None
    if pg_url:
        pg_name = f'issue161_proof_{uuid4().hex}'
        admin_engine = sa.create_engine(pg_url, isolation_level='AUTOCOMMIT')
        with admin_engine.connect() as control:
            control.execute(sa.text(f'CREATE DATABASE "{pg_name}"'))
        uri = sa.engine.make_url(pg_url).set(database=pg_name).render_as_string(hide_password=False)
        migrated = True
    else:
        db_path = tmp_path / 'issue161-proof.db'
        uri = f'sqlite:///{db_path.as_posix()}'
        migrated = False

    monkeypatch.setenv('FLASK_ENV', 'testing')
    monkeypatch.setenv('UPLOAD_FOLDER', str(upload_dir))
    monkeypatch.setenv('REDIS_URL', url)
    monkeypatch.setenv('RQ_REDIS_URL', url)
    monkeypatch.setattr(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI', uri)
    monkeypatch.setattr(tasks, '_rq_queue', None)

    conn = redis.from_url(url)
    conn.flushdb()
    app = None
    try:
        app = make_app(uri, upload_dir, migrated=migrated)
        yield app, uri, upload_dir, conn
    finally:
        if app is not None:
            with app.app_context():
                db.session.remove()
                db.engine.dispose()
        tasks._rq_queue = None
        try:
            conn.flushdb()
        finally:
            conn.close()
        if admin_engine is not None:
            try:
                with admin_engine.connect() as control:
                    control.execute(sa.text(f'DROP DATABASE IF EXISTS "{pg_name}" WITH (FORCE)'))
            finally:
                admin_engine.dispose()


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
        assert 'generated' not in {j.status for j in rows}
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert 'generated' not in {ps.pdf_status for ps in payslips}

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


def test_concurrent_retries_create_one_batch_one_rq_job_and_one_set_of_pdfs(proof_app, monkeypatch):
    from rq import Queue, SimpleWorker

    import payroll_engine.pdf as pdf_module
    import payroll_engine.tasks as tasks

    app, uri, upload_dir, conn = proof_app
    if not uri.startswith('postgresql'):
        pytest.skip('Concurrent retry proof requires disposable PostgreSQL via TEST_DATABASE_URL')

    client, cid, uid, rid, approval = _review_month(app)

    # Approval commits the run and payslips, then the process dies before the
    # route can create/commit the PDF batch. The run is pending with no batch.
    with (
        patch('payroll_engine.webhooks.fire_webhook'),
        patch(
            'payroll_engine.tasks.enqueue_run_pdfs',
            return_value=tasks.BatchDispatch(None, 0, 'unavailable'),
        ),
    ):
        approved = client.post(
            '/payroll/approve',
            data=approval,
            headers={'X-Approval-Outcome': 'json', 'Idempotency-Key': approval['idempotency_key']},
        )
    assert approved.status_code == 200, approved.get_data(as_text=True)
    assert approved.get_json()['outcome'] == 'approved'
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.status == 'completed'
        assert run.pdf_pending is True
        assert run.pdf_batch_id is None
        assert PayslipGenerationJob.query.filter_by(company_id=cid).count() == 0
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert len(payslips) == len(CASES)
        assert {ps.pdf_status for ps in payslips} == {'not_generated'}

    real_queue = Queue('pdf_generation', connection=conn)
    enqueue_calls = []
    calls_lock = threading.Lock()
    hook_entered = threading.Event()
    observations = {}

    def before_enqueue():
        # Runs inside the serialized critical section after the batch commit
        # and immediately before the real RQ enqueue. A separate database
        # connection proves the rows are already visible and committed, and
        # the RQ job does not exist yet, so a worker cannot outrun the commit.
        check_engine = sa.create_engine(uri)
        try:
            with check_engine.connect() as check:
                row = (
                    check.execute(
                        sa.text('SELECT pdf_batch_id, pdf_pending FROM payroll_run WHERE id = :rid'),
                        {'rid': rid},
                    )
                    .mappings()
                    .one()
                )
                batch_id = row['pdf_batch_id']
                job_rows = (
                    check.execute(
                        sa.text(
                            'SELECT payslip_id, status, batch_id, rq_job_id '
                            'FROM payslip_generation_job '
                            'WHERE company_id = :cid AND batch_id = :batch_id'
                        ),
                        {'cid': cid, 'batch_id': batch_id},
                    )
                    .mappings()
                    .all()
                )
        finally:
            check_engine.dispose()
        observations.update(
            batch_id=batch_id,
            committed_pending=bool(row['pdf_pending']),
            committed_job_count=len(job_rows),
            committed_statuses={job['status'] for job in job_rows},
            committed_rq_job_id=job_rows[0]['rq_job_id'] if job_rows else None,
            rq_absent_before_enqueue=real_queue.fetch_job(f'run-pdfs-{batch_id}') is None,
        )
        hook_entered.set()
        # Keep the first request inside the critical section long enough for
        # the second simultaneous retry to reach the contention point.
        time.sleep(1.0)

    class RecordingQueue:
        def __init__(self, wrapped):
            self.wrapped = wrapped

        def fetch_job(self, job_id):
            return self.wrapped.fetch_job(job_id)

        def enqueue(self, *args, **kwargs):
            before_enqueue()
            with calls_lock:
                enqueue_calls.append((args, kwargs))
            return self.wrapped.enqueue(*args, **kwargs)

    monkeypatch.setattr(tasks, '_rq_queue', RecordingQueue(real_queue))

    clients = (client, client_for(app, cid, uid))
    barrier = threading.Barrier(2)

    def retry_route(retry_client):
        barrier.wait(timeout=15)
        return retry_client.post(f'/payroll/{rid}/retry-pdfs')

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(retry_route, retry_client) for retry_client in clients]
        assert hook_entered.wait(timeout=30), 'the first retry never reached RQ enqueue'
        responses = [future.result(timeout=30) for future in futures]

    assert all(response.status_code == 302 for response in responses)
    batch_id = observations['batch_id']
    expected_location = f'/payroll/batch-pdf/{batch_id}/status?run_id={rid}'
    assert responses[0].headers['Location'].endswith(expected_location)
    assert responses[0].headers['Location'] == responses[1].headers['Location']
    assert len(enqueue_calls) == 1, enqueue_calls
    assert observations['committed_pending'] is True
    assert observations['committed_job_count'] == len(CASES)
    assert observations['committed_statuses'] == {'queued'}
    assert observations['committed_rq_job_id'] == f'run-pdfs-{batch_id}'
    assert observations['rq_absent_before_enqueue'] is True

    assert len(real_queue) == 1
    rq_job = real_queue.fetch_job(f'run-pdfs-{batch_id}')
    assert rq_job is not None
    rq_status = rq_job.get_status(refresh=True)
    rq_status = getattr(rq_status, 'value', rq_status)
    assert str(rq_status).lower() == 'queued'
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        original_job_ids = sorted(job.id for job in rows)
        assert len(rows) == len(CASES)
        assert len({job.payslip_id for job in rows}) == len(CASES)
        assert {job.status for job in rows} == {'queued'}
        assert {job.rq_job_id for job in rows} == {f'run-pdfs-{batch_id}'}

    generated_file_keys = []

    def fake_success(*args, **kwargs):
        generated_file_keys.append(args[0].get('id'))
        return _fake_fast_generate(*args, **kwargs)

    monkeypatch.setattr(pdf_module, 'generate_payslip', fake_success)
    worker = SimpleWorker([real_queue], connection=conn)
    worker.work(burst=True)

    assert len(generated_file_keys) == len(CASES)
    assert len(set(generated_file_keys)) == len(CASES)
    pdf_files = sorted((upload_dir / 'payslips').rglob('*.pdf'))
    assert len(pdf_files) == len(CASES)
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is False
        assert run.pdf_batch_id is None
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(job.id for job in rows) == original_job_ids
        assert {job.status for job in rows} == {'generated'}
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert {ps.pdf_status for ps in payslips} == {'generated'}
        assert len({ps.pdf_file_path for ps in payslips}) == len(CASES)
        assert all(ps.pdf_file_path and os.path.exists(ps.pdf_file_path) for ps in payslips)
    assert len(real_queue) == 0
