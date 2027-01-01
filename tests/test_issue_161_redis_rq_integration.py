"""Issue #161 real Redis + RQ worker proof (opt-in, disposable services only).

Run with:
    TEST_DATABASE_URL=postgresql://postgres@127.0.0.1:54329/issue161_test \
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
- a slow live job is not replaced while the queue reports it started, nor
  while its queue state cannot be verified
- an interrupted job is retried only after queue maintenance records it as
  failed/abandoned; overlapping retries reuse the same batch and enqueue once
- after a restart with an empty upload folder, both download endpoints return
  all 10 readable PDFs (parsed with pypdf)
"""

import io
import os
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch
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
    from helpers import write_synthetic_pdf

    emp_data = args[0]
    output_dir = kwargs['output_dir']
    file_key = kwargs['file_key']
    return write_synthetic_pdf(
        os.path.join(output_dir, f'{file_key}.pdf'),
        f'Payslip {emp_data.get("id")} Synthetic NET PAY',
    )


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


def _normalize_job_status(job):
    status = job.get_status(refresh=True)
    value = getattr(status, 'value', status)
    return str(value).strip().lower()


def _assert_ten_readable_pdfs_in_zip(response):
    from pypdf import PdfReader

    assert response.status_code == 200
    assert response.mimetype == 'application/zip'
    assert 'attachment' in response.headers.get('Content-Disposition', '')
    with zipfile.ZipFile(io.BytesIO(response.data)) as archive:
        names = archive.namelist()
        assert len(names) == len(CASES) == 10
        assert len(set(names)) == 10
        assert all(name.endswith('.pdf') for name in names)
        for name in names:
            raw = archive.read(name)
            assert raw.startswith(b'%PDF-')
            reader = PdfReader(io.BytesIO(raw))
            assert len(reader.pages) >= 1
            text = reader.pages[0].extract_text() or ''
            assert 'Payslip' in text
            assert 'NET PAY' in text.upper()


def test_real_redis_slow_live_job_is_not_replaced(proof_app, monkeypatch):
    from rq import Queue, SimpleWorker

    import payroll_engine.pdf as pdf_module
    import payroll_engine.tasks as tasks

    app, _uri, _upload, conn = proof_app
    client, cid, uid, rid, approval = _review_month(app)
    _approve(app, client, cid, approval)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        assert batch_id
        rq_job_id = f'run-pdfs-{batch_id}'
        rows = (
            PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id)
            .order_by(PayslipGenerationJob.id)
            .all()
        )
        assert len(rows) == len(CASES)
        original_job_ids = sorted(job.id for job in rows)

    real_queue = Queue('pdf_generation', connection=conn)
    enqueue_calls = []

    class RecordingQueue:
        def fetch_job(self, job_id):
            return real_queue.fetch_job(job_id)

        def enqueue(self, *args, **kwargs):
            enqueue_calls.append((args, kwargs))
            return real_queue.enqueue(*args, **kwargs)

    monkeypatch.setattr(tasks, '_rq_queue', RecordingQueue())

    started = threading.Event()
    release = threading.Event()
    real_generate = pdf_module.generate_payslip

    def blocked_generate(*args, **kwargs):
        started.set()
        if not release.wait(timeout=30):
            raise RuntimeError('test did not release blocked PDF generation')
        return real_generate(*args, **kwargs)

    monkeypatch.setattr(pdf_module, 'generate_payslip', blocked_generate)

    controller_errors = []
    observations = {}

    def controller():
        try:
            assert started.wait(timeout=30), 'worker never reached PDF generation'
            with app.app_context():
                run = db.session.get(PayrollRun, rid)
                assert run.pdf_batch_id == batch_id
                assert run.pdf_pending is True
                rows = (
                    PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id)
                    .order_by(PayslipGenerationJob.id)
                    .all()
                )
                assert sorted(job.id for job in rows) == original_job_ids
                statuses = {job.id: job.status for job in rows}
                assert list(statuses.values()).count('running') == 1
                assert sum(1 for status in statuses.values() if status == 'queued') == len(CASES) - 1
                snapshot = {
                    'statuses': dict(statuses),
                    'payslip_statuses': {
                        ps.id: ps.pdf_status for ps in Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
                    },
                }

            live_queue = Queue('pdf_generation', connection=conn)
            live_job = live_queue.fetch_job(rq_job_id)
            assert live_job is not None
            assert _normalize_job_status(live_job) in ('started', 'busy')

            retry_client = client_for(app, cid, uid)
            for _ in range(2):
                response = retry_client.post(f'/payroll/{rid}/retry-pdfs')
                assert response.status_code == 302
                assert f'/payroll/batch-pdf/{batch_id}/status?run_id={rid}' in response.headers['Location']
            assert enqueue_calls == []

            progress = retry_client.get(f'/payroll/batch-pdf/{batch_id}/status')
            assert progress.status_code == 200
            html = progress.get_data(as_text=True)
            assert 'In Progress' in html
            assert 'Download ZIP' not in html
            assert 'location.reload' in html
            assert f'/payroll/{rid}/retry-pdfs' not in html

            # Redis read failure: queue state cannot be verified. Keep the
            # committed batch and the running rows exactly as the worker owns
            # them; do not enqueue a replacement.
            class UnreadableQueue:
                def fetch_job(self, job_id):
                    raise RuntimeError('synthetic redis read failure')

                def enqueue(self, *args, **kwargs):
                    enqueue_calls.append((args, kwargs))
                    raise AssertionError('unverified queue state must not enqueue a replacement')

            monkeypatch.setattr(tasks, '_rq_queue', UnreadableQueue())
            response = retry_client.post(f'/payroll/{rid}/retry-pdfs')
            assert response.status_code == 302
            assert response.headers['Location'].endswith(f'/payroll/runs/{rid}')
            assert enqueue_calls == []

            with app.app_context():
                run = db.session.get(PayrollRun, rid)
                rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
                assert run.pdf_batch_id == batch_id
                assert run.pdf_pending is True
                assert sorted(job.id for job in rows) == original_job_ids
                assert {job.id: job.status for job in rows} == snapshot['statuses']
                assert {
                    ps.id: ps.pdf_status for ps in Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
                } == snapshot['payslip_statuses']
            observations['checked'] = True
        except BaseException as exc:  # pragma: no cover - proof failure path
            import traceback

            controller_errors.append((exc, traceback.format_exc()))
        finally:
            release.set()

    worker = SimpleWorker([real_queue], connection=conn)
    controller_thread = threading.Thread(target=controller, daemon=True)
    controller_thread.start()
    try:
        worked = worker.work(burst=True)
    finally:
        release.set()
        controller_thread.join(timeout=60)
    assert not controller_thread.is_alive(), 'controller thread did not finish'
    if controller_errors:
        exc, formatted = controller_errors[0]
        raise AssertionError(f'controller assertions failed:\n{formatted}') from exc
    assert observations.get('checked') is True
    assert worked is True
    assert enqueue_calls == []

    from pypdf import PdfReader

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is False
        assert run.pdf_batch_id is None
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(job.id for job in rows) == original_job_ids
        assert {job.status for job in rows} == {'generated'}
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert len(payslips) == len(CASES)
        assert {ps.pdf_status for ps in payslips} == {'generated'}
        for payslip in payslips:
            assert payslip.pdf_file_path and os.path.exists(payslip.pdf_file_path)
            assert len(PdfReader(payslip.pdf_file_path).pages) >= 1
    assert len(real_queue) == 0


def test_real_redis_interrupted_job_retried_after_queue_records_abandoned(proof_app, monkeypatch, tmp_path):
    from pypdf import PdfReader
    from rq import Queue, SimpleWorker
    from rq.registry import StartedJobRegistry

    import payroll_engine.tasks as tasks

    app, uri, upload_dir, conn = proof_app
    if not uri.startswith('postgresql'):
        pytest.skip('Abandoned-job concurrent retry proof requires disposable PostgreSQL via TEST_DATABASE_URL')

    redis_url = _redis_url()
    client, cid, uid, rid, approval = _review_month(app)
    _approve(app, client, cid, approval)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        assert batch_id
        rq_job_id = f'run-pdfs-{batch_id}'
        original_job_ids = sorted(
            job.id for job in PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        )

    real_queue = Queue('pdf_generation', connection=conn)
    marker = tmp_path / 'stalled-worker.marker'
    project_root = Path(__file__).resolve().parents[1]
    child_script = """
import os
import pathlib
import time

import redis
from rq import Queue, SimpleWorker

import payroll_engine.pdf as pdf_module

marker = pathlib.Path(os.environ['PROOF_STALL_MARKER'])


def stalled_generate(*args, **kwargs):
    marker.write_text('started', encoding='utf-8')
    time.sleep(300)
    raise RuntimeError('stalled worker should have been interrupted')


pdf_module.generate_payslip = stalled_generate


class ShortTtlWorker(SimpleWorker):
    # Accelerate the started-job registry expiry without changing the app: the
    # real RQ maintenance cleanup still marks the expired job failed/abandoned.
    def get_heartbeat_ttl(self, job):
        return 1


conn = redis.from_url(os.environ['REDIS_URL'])
queue = Queue('pdf_generation', connection=conn)
ShortTtlWorker([queue], connection=conn).work(burst=True)
"""
    child_env = os.environ.copy()
    child_env.update(
        FLASK_ENV='testing',
        DATABASE_URL=uri,
        UPLOAD_FOLDER=str(upload_dir),
        REDIS_URL=redis_url,
        RQ_REDIS_URL=redis_url,
        PROOF_STALL_MARKER=str(marker),
    )
    process = subprocess.Popen(
        [sys.executable, '-c', child_script],
        cwd=str(project_root),
        env=child_env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + 30
        while not marker.exists():
            if process.poll() is not None:
                stdout, stderr = process.communicate(timeout=5)
                raise AssertionError(
                    f'worker exited before stalling rc={process.returncode}\nSTDOUT:\n{stdout}\nSTDERR:\n{stderr}'
                )
            if time.time() > deadline:
                raise AssertionError('worker never reached stalled PDF generation')
            time.sleep(0.05)
        process.kill()
        process.communicate(timeout=10)
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate(timeout=10)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(job.id for job in rows) == original_job_ids
        statuses = {job.id: job.status for job in rows}
        assert list(statuses.values()).count('running') == 1
        assert sum(1 for status in statuses.values() if status == 'queued') == len(CASES) - 1

    # The worker process is gone. Once its started-registry lease expires, the
    # queue job still reports "started" until a worker runs maintenance, so an
    # age/missing-heartbeat retry must not replace it.
    deadline = time.time() + 10
    while rq_job_id not in StartedJobRegistry(queue=real_queue).get_expired_job_ids():
        assert time.time() < deadline, 'started-job registry entry did not expire'
        time.sleep(0.1)
    stuck_job = real_queue.fetch_job(rq_job_id)
    assert stuck_job is not None
    assert _normalize_job_status(stuck_job) in ('started', 'busy')

    enqueue_calls = []
    enqueue_lock = threading.Lock()

    class RecordingQueue:
        def fetch_job(self, job_id):
            return real_queue.fetch_job(job_id)

        def enqueue(self, *args, **kwargs):
            with enqueue_lock:
                enqueue_calls.append((args, kwargs))
            return real_queue.enqueue(*args, **kwargs)

    monkeypatch.setattr(tasks, '_rq_queue', RecordingQueue())
    retry_client = client_for(app, cid, uid)
    still_started = retry_client.post(f'/payroll/{rid}/retry-pdfs')
    assert still_started.status_code == 302
    assert enqueue_calls == []
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert {job.id: job.status for job in rows} == statuses
    page = retry_client.get(f'/payroll/batch-pdf/{batch_id}/status')
    html = page.get_data(as_text=True)
    assert 'In Progress' in html
    assert 'Download ZIP' not in html
    assert f'/payroll/{rid}/retry-pdfs' not in html

    # A fresh worker's startup maintenance records the expired job failed with
    # AbandonedJobError.
    reaper = SimpleWorker([real_queue], connection=conn)
    assert reaper.work(burst=True) is False
    failed_job = real_queue.fetch_job(rq_job_id)
    assert failed_job is not None
    assert _normalize_job_status(failed_job) == 'failed'
    latest = failed_job.latest_result()
    exc_text = (latest.exc_string or '') if latest is not None else ''
    assert 'AbandonedJobError' in exc_text, exc_text

    page = retry_client.get(f'/payroll/batch-pdf/{batch_id}/status')
    html = page.get_data(as_text=True)
    assert 'Needs retry' in html
    assert f'/payroll/{rid}/retry-pdfs' in html
    assert 'Download ZIP' not in html
    assert 'location.reload' not in html

    # Two simultaneous retries after queue-confirmed abandonment reuse the same
    # batch/job rows and enqueue exactly one replacement job.
    class SlowRecordingQueue:
        def fetch_job(self, job_id):
            return real_queue.fetch_job(job_id)

        def enqueue(self, *args, **kwargs):
            with enqueue_lock:
                enqueue_calls.append((args, kwargs))
            time.sleep(0.5)
            return real_queue.enqueue(*args, **kwargs)

    monkeypatch.setattr(tasks, '_rq_queue', SlowRecordingQueue())
    clients = (client, client_for(app, cid, uid))
    barrier = threading.Barrier(2)

    def retry_route(retry_api_client):
        barrier.wait(timeout=15)
        return retry_api_client.post(f'/payroll/{rid}/retry-pdfs')

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(retry_route, each_client) for each_client in clients]
        responses = [future.result(timeout=30) for future in futures]

    expected_location = f'/payroll/batch-pdf/{batch_id}/status?run_id={rid}'
    assert all(response.status_code == 302 for response in responses)
    locations = [response.headers['Location'] for response in responses]
    assert all(location.endswith(expected_location) for location in locations), (locations, enqueue_calls)
    assert len(enqueue_calls) == 1, enqueue_calls
    call_args, call_kwargs = enqueue_calls[0]
    assert call_args == ('payroll_engine.tasks.generate_run_pdfs', batch_id, cid)
    assert call_kwargs['job_id'] == rq_job_id
    assert len(real_queue) == 1
    retried_job = real_queue.fetch_job(rq_job_id)
    assert retried_job is not None
    assert _normalize_job_status(retried_job) == 'queued'
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        rows = (
            PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id)
            .order_by(PayslipGenerationJob.id)
            .all()
        )
        assert sorted(job.id for job in rows) == original_job_ids
        assert len(rows) == len(CASES)
        assert {job.status for job in rows} == {'queued'}
        assert {job.rq_job_id for job in rows} == {rq_job_id}
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert len(payslips) == len(CASES)
        assert {ps.pdf_status for ps in payslips} == {'not_generated'}

    monkeypatch.setattr(tasks, '_rq_queue', real_queue)
    worker = SimpleWorker([real_queue], connection=conn)
    assert worker.work(burst=True) is True
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is False
        assert run.pdf_batch_id is None
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(job.id for job in rows) == original_job_ids
        assert {job.status for job in rows} == {'generated'}
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert {ps.pdf_status for ps in payslips} == {'generated'}
        assert len(list(upload_dir.rglob('*.pdf'))) == len(CASES)
        for payslip in payslips:
            assert payslip.pdf_file_path and os.path.exists(payslip.pdf_file_path)
            reader = PdfReader(payslip.pdf_file_path)
            assert len(reader.pages) >= 1
            assert 'Payslip' in (reader.pages[0].extract_text() or '')
    assert len(real_queue) == 0
    page = retry_client.get(f'/payroll/batch-pdf/{batch_id}/status')
    html = page.get_data(as_text=True)
    assert 'Complete' in html
    assert 'Download ZIP' in html


def test_real_redis_restart_empty_uploads_both_downloads_return_ten_readable_pdfs(proof_app, monkeypatch):
    from pypdf import PdfReader
    from rq import Queue, SimpleWorker

    import config
    from payroll_engine import create_app

    app, uri, upload_dir, conn = proof_app
    client, cid, uid, rid, approval = _review_month(app)
    _approve(app, client, cid, approval)

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        assert batch_id

    queue = Queue('pdf_generation', connection=conn)
    worker = SimpleWorker([queue], connection=conn)
    assert worker.work(burst=True) is True
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is False
        assert run.pdf_batch_id is None
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert {ps.pdf_status for ps in payslips} == {'generated'}
        assert all(ps.pdf_file_path and os.path.exists(ps.pdf_file_path) for ps in payslips)
    assert len(list(upload_dir.rglob('*.pdf'))) == len(CASES)

    def wipe_uploads():
        if upload_dir.exists():
            shutil.rmtree(upload_dir)
        upload_dir.mkdir(parents=True, exist_ok=True)
        assert list(upload_dir.rglob('*.pdf')) == []

    def fresh_restart_app():
        monkeypatch.setattr(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI', uri)
        fresh_app = create_app()
        fresh_app.config.update(
            WTF_CSRF_ENABLED=False,
            RATELIMIT_ENABLED=False,
            UPLOAD_FOLDER=str(upload_dir),
        )
        return fresh_app

    def dispose_app(fresh_app):
        with fresh_app.app_context():
            db.session.remove()
            db.engine.dispose()

    # Restart #1: database rows still say generated, uploads folder is empty.
    wipe_uploads()
    batch_app = fresh_restart_app()
    try:
        with batch_app.app_context():
            payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
            assert {ps.pdf_status for ps in payslips} == {'generated'}
            assert all(not os.path.exists(ps.pdf_file_path) for ps in payslips)
        batch_client = client_for(batch_app, cid, uid)
        progress = batch_client.get(f'/payroll/batch-pdf/{batch_id}/status')
        assert progress.status_code == 200
        progress_html = progress.get_data(as_text=True)
        assert f'/payroll/batch-pdf/{batch_id}/download' in progress_html
        batch_download = batch_client.get(f'/payroll/batch-pdf/{batch_id}/download')
        _assert_ten_readable_pdfs_in_zip(batch_download)
        assert len(list(upload_dir.rglob('*.pdf'))) == len(CASES)
    finally:
        dispose_app(batch_app)

    # Restart #2: empty uploads again, download from the run page's button.
    wipe_uploads()
    run_app = fresh_restart_app()
    try:
        with run_app.app_context():
            payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
            assert all(not os.path.exists(ps.pdf_file_path) for ps in payslips)
        run_client = client_for(run_app, cid, uid)
        detail = run_client.get(f'/payroll/runs/{rid}')
        assert detail.status_code == 200
        assert f'/payroll/runs/{rid}/download' in detail.get_data(as_text=True)
        run_download = run_client.get(f'/payroll/runs/{rid}/download')
        _assert_ten_readable_pdfs_in_zip(run_download)
        assert len(list(upload_dir.rglob('*.pdf'))) == len(CASES)
        with run_app.app_context():
            for payslip in Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all():
                assert os.path.exists(payslip.pdf_file_path)
                assert len(PdfReader(payslip.pdf_file_path).pages) >= 1
    finally:
        dispose_app(run_app)


def test_real_pg_redis_restored_queue_after_known_no_send_queues_batch_once(proof_app, monkeypatch):
    from pypdf import PdfReader
    from rq import Queue, SimpleWorker

    import payroll_engine.pdf as pdf_module
    import payroll_engine.tasks as tasks

    app, uri, _upload_dir, conn = proof_app
    if not uri.startswith('postgresql'):
        pytest.skip('Restored-queue known-no-send proof requires disposable PostgreSQL via TEST_DATABASE_URL')

    client, cid, _uid, rid, approval = _review_month(app)
    with (
        patch('payroll_engine.webhooks.fire_webhook'),
        patch('payroll_engine.tasks._get_queue', return_value=None),
    ):
        response = client.post(
            '/payroll/approve',
            data=approval,
            headers={'X-Approval-Outcome': 'json', 'Idempotency-Key': approval['idempotency_key']},
        )
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()['outcome'] == 'approved'

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        assert batch_id
        assert run.pdf_pending is True
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert len(rows) == len(CASES)
        assert {row.status for row in rows} == {'queued'}
        assert {row.rq_job_id for row in rows} == {'never-sent'}
        original_job_ids = sorted(row.id for row in rows)

    real_queue = Queue('pdf_generation', connection=conn)
    rq_job_id = f'run-pdfs-{batch_id}'
    assert len(real_queue) == 0

    # With the queue restored but no record of this never-sent batch, the
    # progress page shows that durable distinction and offers Retry.
    progress = client.get(f'/payroll/batch-pdf/{batch_id}/status')
    assert progress.status_code == 200
    html = progress.get_data(as_text=True)
    assert 'id="pdf-batch-not-sent"' in html
    assert 'never sent to the queue' in html
    assert 'Pending' in html
    assert 'Download ZIP' not in html
    assert f'/payroll/{rid}/retry-pdfs' in html

    enqueue_calls = []
    observations = {}
    hook_errors = []

    class DurableMarkerCheckingQueue:
        def fetch_job(self, job_id):
            return real_queue.fetch_job(job_id)

        def enqueue(self, *args, **kwargs):
            # Runs after the batch/marker commit and before the real RQ send.
            # A separate connection proves the marker already left never-sent.
            try:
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
                        job_rows = (
                            check.execute(
                                sa.text(
                                    'SELECT batch_id, status, rq_job_id FROM payslip_generation_job '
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
                    committed_batch_id=row['pdf_batch_id'],
                    committed_pending=bool(row['pdf_pending']),
                    committed_count=len(job_rows),
                    committed_statuses={job_row['status'] for job_row in job_rows},
                    committed_markers={job_row['rq_job_id'] for job_row in job_rows},
                    rq_absent_before_enqueue=real_queue.fetch_job(rq_job_id) is None,
                )
            except Exception as exc:
                hook_errors.append(repr(exc))
            enqueue_calls.append((args, kwargs))
            return real_queue.enqueue(*args, **kwargs)

    monkeypatch.setattr(tasks, '_rq_queue', DurableMarkerCheckingQueue())
    retried = client.post(f'/payroll/{rid}/retry-pdfs')
    assert retried.status_code == 302
    assert retried.headers['Location'].endswith(f'/payroll/batch-pdf/{batch_id}/status?run_id={rid}')
    assert not hook_errors, hook_errors
    assert len(enqueue_calls) == 1
    args, kwargs = enqueue_calls[0]
    assert args == ('payroll_engine.tasks.generate_run_pdfs', batch_id, cid)
    assert kwargs['job_id'] == rq_job_id
    assert kwargs['job_timeout'] == '15m'
    assert observations['committed_batch_id'] == batch_id
    assert observations['committed_pending'] is True
    assert observations['committed_count'] == len(CASES)
    assert observations['committed_statuses'] == {'queued'}
    assert observations['committed_markers'] == {rq_job_id}
    assert observations['rq_absent_before_enqueue'] is True

    # Repeating Retry while the restored queue reports one queued job adds none.
    repeated = client.post(f'/payroll/{rid}/retry-pdfs')
    assert repeated.status_code == 302
    assert repeated.headers['Location'].endswith(f'/payroll/batch-pdf/{batch_id}/status?run_id={rid}')
    assert len(enqueue_calls) == 1
    assert len(real_queue) == 1
    rq_job = real_queue.fetch_job(rq_job_id)
    assert rq_job is not None
    assert _normalize_job_status(rq_job) == 'queued'
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(row.id for row in rows) == original_job_ids
        assert {row.status for row in rows} == {'queued'}
        assert {row.rq_job_id for row in rows} == {rq_job_id}

    # The real worker consumes that one job and produces all readable PDFs.
    monkeypatch.setattr(tasks, '_rq_queue', real_queue)
    monkeypatch.setattr(pdf_module, 'generate_payslip', _fake_fast_generate)
    worker = SimpleWorker([real_queue], connection=conn)
    assert worker.work(burst=True) is True
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is False
        assert run.pdf_batch_id is None
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(row.id for row in rows) == original_job_ids
        assert {row.status for row in rows} == {'generated'}
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert len(payslips) == len(CASES)
        assert {ps.pdf_status for ps in payslips} == {'generated'}
        for payslip in payslips:
            assert payslip.pdf_file_path and os.path.exists(payslip.pdf_file_path)
            assert len(PdfReader(payslip.pdf_file_path).pages) >= 1
    assert len(real_queue) == 0


def test_real_pg_redis_ambiguous_missing_queue_records_queue_nothing(proof_app):
    from rq import Queue

    app, uri, _upload_dir, conn = proof_app
    if not uri.startswith('postgresql'):
        pytest.skip('Ambiguous missing-record proof requires disposable PostgreSQL via TEST_DATABASE_URL')

    client, cid, _uid, rid, approval = _review_month(app)
    with (
        patch('payroll_engine.webhooks.fire_webhook'),
        patch('payroll_engine.tasks._get_queue', return_value=None),
    ):
        response = client.post(
            '/payroll/approve',
            data=approval,
            headers={'X-Approval-Outcome': 'json', 'Idempotency-Key': approval['idempotency_key']},
        )
    assert response.status_code == 200, response.get_data(as_text=True)
    assert response.get_json()['outcome'] == 'approved'

    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        batch_id = run.pdf_batch_id
        assert batch_id
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert rows
        original_job_ids = sorted(row.id for row in rows)
        first_payslip_id = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).order_by(Payslip.id).first().id

    real_queue = Queue('pdf_generation', connection=conn)
    assert len(real_queue) == 0
    for marker in (None, f'run-pdfs-{batch_id}'):
        with app.app_context():
            rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
            for row in rows:
                row.rq_job_id = marker
            db.session.commit()
            original_statuses = {row.id: row.status for row in rows}
            original_markers = {row.id: row.rq_job_id for row in rows}

        inline_generate = MagicMock(side_effect=AssertionError('ambiguous batch must not start inline generation'))
        with patch('payroll_engine.pdf.generate_payslip', inline_generate):
            responses = [
                client.post(f'/payroll/{rid}/retry-pdfs'),
                client.get(f'/payroll/batch-pdf/{batch_id}/download'),
                client.get(f'/payroll/runs/{rid}/download'),
                client.get(f'/payslips/{first_payslip_id}/download'),
                client.post(f'/payroll/{rid}/retry-pdf/{first_payslip_id}'),
            ]
            assert all(resp.status_code == 302 for resp in responses), marker
            assert all('application/zip' not in resp.headers.get('Content-Type', '') for resp in responses), marker
            inline_generate.assert_not_called()
            page = client.get(f'/payroll/batch-pdf/{batch_id}/status')

        assert page.status_code == 200
        html = page.get_data(as_text=True)
        assert 'cannot be verified' in html, marker
        assert 'Pending' in html, marker
        assert 'Needs retry' not in html, marker
        assert f'/payroll/{rid}/retry-pdfs' not in html, marker
        assert 'Download ZIP' not in html, marker
        assert len(real_queue) == 0
        with app.app_context():
            db.session.expire_all()
            run = db.session.get(PayrollRun, rid)
            assert run.pdf_batch_id == batch_id
            assert run.pdf_pending is True
            rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
            assert sorted(row.id for row in rows) == original_job_ids
            assert {row.id: row.status for row in rows} == original_statuses
            assert {row.id: row.rq_job_id for row in rows} == original_markers
            assert (
                Payslip.query.filter_by(company_id=cid, payroll_run_id=rid)
                .filter(Payslip.pdf_status == 'generated')
                .count()
                == 0
            )


def test_real_pg_redis_simultaneous_retry_and_download_cannot_both_start_generation(proof_app, monkeypatch):
    from rq import Queue, SimpleWorker

    import payroll_engine.pdf as pdf_module
    import payroll_engine.tasks as tasks

    app, uri, upload_dir, conn = proof_app
    if not uri.startswith('postgresql'):
        pytest.skip('Concurrent Retry/download proof requires disposable PostgreSQL via TEST_DATABASE_URL')

    client, cid, uid, rid, approval = _review_month(app)
    with (
        patch('payroll_engine.webhooks.fire_webhook'),
        patch('payroll_engine.tasks._get_queue', return_value=None),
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
        batch_id = run.pdf_batch_id
        assert batch_id
        assert run.pdf_pending is True
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert len(rows) == len(CASES)
        assert {row.rq_job_id for row in rows} == {'never-sent'}
        original_job_ids = sorted(row.id for row in rows)

    real_queue = Queue('pdf_generation', connection=conn)
    rq_job_id = f'run-pdfs-{batch_id}'
    assert len(real_queue) == 0

    hook_entered = threading.Event()
    release_hook = threading.Event()
    enqueue_calls = []
    enqueue_lock = threading.Lock()
    hook_errors = []

    class BlockingQueue:
        def fetch_job(self, job_id):
            return real_queue.fetch_job(job_id)

        def enqueue(self, *args, **kwargs):
            with enqueue_lock:
                enqueue_calls.append((args, kwargs))
            hook_entered.set()
            if not release_hook.wait(timeout=30):
                hook_errors.append('Retry enqueue hook was not released')
            return real_queue.enqueue(*args, **kwargs)

    monkeypatch.setattr(tasks, '_rq_queue', BlockingQueue())
    retry_responses = {}
    download_responses = {}
    thread_errors = []

    def do_retry():
        try:
            retry_client = client_for(app, cid, uid)
            retry_responses['response'] = retry_client.post(f'/payroll/{rid}/retry-pdfs')
        except BaseException as exc:  # pragma: no cover - proof failure path
            thread_errors.append(('retry', repr(exc)))

    def do_download():
        try:
            download_client = client_for(app, cid, uid)
            download_responses['response'] = download_client.get(f'/payroll/batch-pdf/{batch_id}/download')
        except BaseException as exc:  # pragma: no cover - proof failure path
            thread_errors.append(('download', repr(exc)))

    inline_generate = MagicMock(
        side_effect=AssertionError('download started inline generation while Retry held the lock')
    )
    with patch('payroll_engine.pdf.generate_payslip', inline_generate):
        retry_thread = threading.Thread(target=do_retry, daemon=True)
        retry_thread.start()
        assert hook_entered.wait(timeout=30), 'Retry never reached RQ enqueue'
        download_thread = threading.Thread(target=do_download, daemon=True)
        download_thread.start()
        # Retry holds the per-run lock inside enqueue. The download must wait
        # at that lock rather than start inline generation.
        time.sleep(0.5)
        assert download_thread.is_alive(), 'download bypassed the per-run lock held by Retry'
        assert 'response' not in download_responses
        release_hook.set()
        retry_thread.join(timeout=30)
        download_thread.join(timeout=30)
    assert not retry_thread.is_alive()
    assert not download_thread.is_alive()
    assert not thread_errors, thread_errors
    assert not hook_errors, hook_errors
    inline_generate.assert_not_called()

    assert len(enqueue_calls) == 1
    args, kwargs = enqueue_calls[0]
    assert args == ('payroll_engine.tasks.generate_run_pdfs', batch_id, cid)
    assert kwargs['job_id'] == rq_job_id
    retry = retry_responses['response']
    download = download_responses['response']
    assert retry.status_code == 302
    assert retry.headers['Location'].endswith(f'/payroll/batch-pdf/{batch_id}/status?run_id={rid}')
    assert download.status_code == 302
    assert 'application/zip' not in download.headers.get('Content-Type', '')
    assert len(real_queue) == 1
    assert list(upload_dir.rglob('*.pdf')) == []
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_batch_id == batch_id
        assert run.pdf_pending is True
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(row.id for row in rows) == original_job_ids
        assert {row.status for row in rows} == {'queued'}
        assert {row.rq_job_id for row in rows} == {rq_job_id}

    generated_keys = []

    def counting_generate(*args, **kwargs):
        generated_keys.append(args[0].get('id'))
        return _fake_fast_generate(*args, **kwargs)

    monkeypatch.setattr(tasks, '_rq_queue', real_queue)
    monkeypatch.setattr(pdf_module, 'generate_payslip', counting_generate)
    worker = SimpleWorker([real_queue], connection=conn)
    assert worker.work(burst=True) is True
    assert len(generated_keys) == len(CASES)
    assert len(set(generated_keys)) == len(CASES)
    with app.app_context():
        run = db.session.get(PayrollRun, rid)
        assert run.pdf_pending is False
        assert run.pdf_batch_id is None
        rows = PayslipGenerationJob.query.filter_by(company_id=cid, batch_id=batch_id).all()
        assert sorted(row.id for row in rows) == original_job_ids
        assert {row.status for row in rows} == {'generated'}
        payslips = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).all()
        assert {ps.pdf_status for ps in payslips} == {'generated'}
        assert all(ps.pdf_file_path and os.path.exists(ps.pdf_file_path) for ps in payslips)
    assert len(real_queue) == 0
