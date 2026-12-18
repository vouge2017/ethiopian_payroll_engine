"""RQ background tasks for PDF generation.

Provides:
- generate_payslip_pdf: per-payslip PDF generation job
- generate_run_pdfs: ONE worker job that generates every outstanding payslip
  PDF for a run's active batch
- enqueue_run_pdfs: create/resume the run's single recoverable batch and
  dispatch its worker job
- get_batch_status: aggregate status for a batch

RQ is optional — if Redis is unavailable, callers fall back to inline generation.
Issue #161: the database batch is committed before RQ sees the job, `pdf_pending`
stays true until generation succeeds, and retries reuse the same batch/job rows.
"""

import contextlib
import logging
import os
import threading
import uuid
from typing import NamedTuple

from payroll_engine.worker_health import beat, note_job_failure, note_job_success

try:
    from rq.timeouts import JobTimeoutException
except ImportError:  # pragma: no cover - rq is optional outside workers
    JobTimeoutException = None

logger = logging.getLogger('payroll_engine.tasks')

# RQ is optional; graceful fallback if Redis isn't configured
_rq_queue = None

# Short Redis timeouts (issue #161): a dead Redis must fail fast instead of
# hanging the approval request until the gateway times out.
REDIS_CONNECT_TIMEOUT_SECONDS = 2
REDIS_SOCKET_TIMEOUT_SECONDS = 2
PDF_JOB_TIMEOUT = '15m'
PDF_RESULT_TTL = 3600
PDF_QUEUE_NAME = 'pdf_generation'

_ACTIVE_RQ_STATUSES = {'queued', 'started', 'deferred', 'scheduled'}

# Dedicated PostgreSQL advisory-lock namespace for serializing one run's PDF
# batch creation and dispatch across requests/processes.
PDF_ENQUEUE_LOCK_NAMESPACE = 161001
_LOCAL_ENQUEUE_LOCKS = {}
_LOCAL_ENQUEUE_LOCKS_GUARD = threading.Lock()


class BatchDispatch(NamedTuple):
    """Outcome of ensuring a run's active PDF batch is dispatched."""

    batch_id: str | None
    job_count: int
    state: str  # enqueued | active | unavailable | complete


def _get_queue():
    """Get or create the RQ queue. Returns None if Redis is unavailable."""
    global _rq_queue
    if _rq_queue is not None:
        return _rq_queue

    redis_url = os.environ.get('REDIS_URL') or os.environ.get('REDISTOGO_URL')
    if not redis_url:
        return None

    try:
        import redis
        from rq import Queue

        conn = redis.from_url(
            redis_url,
            socket_connect_timeout=REDIS_CONNECT_TIMEOUT_SECONDS,
            socket_timeout=REDIS_SOCKET_TIMEOUT_SECONDS,
        )
        conn.ping()  # fail fast if Redis is down
        _rq_queue = Queue(PDF_QUEUE_NAME, connection=conn)
        return _rq_queue
    except Exception as e:
        logger.warning('RQ/Redis unavailable, falling back to inline PDF generation: %s', type(e).__name__)
        return None


def _rq_job_id(batch_id):
    """Deterministic RQ id: retries can never fan out into duplicate jobs."""
    return f'run-pdfs-{batch_id}'


def generate_payslip_pdf(job_id):
    """RQ worker function: generate a single payslip PDF.

    Called by the RQ worker. Updates PayslipGenerationJob status
    and the Payslip's pdf_status/pdf_file_path.

    Args:
        job_id: PayslipGenerationJob.id
    """
    from payroll_engine import create_app

    app = create_app()
    with app.app_context():
        _generate_payslip_pdf(job_id)


def _generate_payslip_pdf(job_id):
    """Generate one payslip PDF inside an existing app context.

    `generate_run_pdfs` processes a whole batch inside ONE app context, so it
    calls this directly instead of building a new Flask app per payslip.
    """
    from payroll_engine import db
    from payroll_engine.ethiopian_calendar import format_ethiopian_period
    from payroll_engine.models import Company, PayrollRun, Payslip, PayslipGenerationJob
    from payroll_engine.pdf import generate_payslip

    job = db.session.get(PayslipGenerationJob, job_id)
    if not job:
        logger.error('PayslipGenerationJob %s not found', job_id)
        return

    if job.company_id:
        # Tenant-stamped job (2026-08+): structural scoping applies.
        payslip = Payslip.query.filter_by(id=job.payslip_id, company_id=job.company_id).first()
    else:
        # Legacy job row created before company stamping — server-side id
        payslip = db.session.get(Payslip, job.payslip_id)  # tenant-ok: pre-stamping legacy rows only
    if not payslip:
        job.status = 'failed'
        job.error_message = 'Payslip not found'
        db.session.commit()
        return

    # Retries must be idempotent. A generated job whose file still exists is
    # already done; a generated job whose file was lost is regenerated.
    if (
        job.status == 'generated'
        and payslip.pdf_status == 'generated'
        and payslip.pdf_file_path
        and os.path.exists(payslip.pdf_file_path)
    ):
        return

    emp = payslip.employee
    if not emp:
        job.status = 'failed'
        job.error_message = 'Employee not found for payslip'
        db.session.commit()
        return

    job.status = 'running'
    payslip.pdf_status = 'generating'
    db.session.commit()

    try:
        from payroll_engine.frozen_payslip import payslip_pdf_figures
        from payroll_engine.payroll import generate_calculation_flow

        run = PayrollRun.query.filter_by(id=payslip.payroll_run_id, company_id=payslip.company_id).first()
        company = db.session.get(Company, run.company_id) if run else None
        company_info = {
            'name': company.name if company else 'Company',
            'address': company.address if company else '',
            'tin': company.tin if company else '',
            'phone': company.phone if company else '',
            'logo_path': os.path.join('payroll_engine', 'static', company.logo_path)
            if company and company.logo_path
            else '',
        }

        emp_data = {
            'id': emp.employee_id,
            'name': emp.name,
            # Frozen month figures, never today's employee record.
            **payslip_pdf_figures(payslip),
            'bank': emp.bank_or_telebirr or '',
            'department': emp.department or '',
            'position': emp.position or '',
            'period': format_ethiopian_period(run.run_date) if run.run_date else (run.period or ''),
            'tax_explanation': '',
            # Earnings/deduction lines snapshotted by the elements engine
            # at approval time. The PDF renders these rather than
            # recomputing, so it always shows what was actually paid.
            'line_items': payslip.line_items,
        }
        from datetime import date

        from payroll_engine.services.worksheet_review import published_row

        snapshot = published_row(payslip)
        if snapshot:
            emp_data.update(snapshot)
            emp_data['period'] = format_ethiopian_period(date.fromisoformat(snapshot['worksheet_period_start']))
        from payroll_engine.rule_errors import MissingPayrollRuleError, PayrollRuleLookupError

        try:
            emp_data['calc_flow'] = None if emp_data.get('correction_note') else generate_calculation_flow(emp_data)
        except (MissingPayrollRuleError, PayrollRuleLookupError):
            emp_data['calc_flow'] = None

        from flask import current_app

        output_dir = os.path.join(
            current_app.config['UPLOAD_FOLDER'], 'payslips', str(payslip.company_id), str(payslip.payroll_run_id)
        )
        pdf_path = generate_payslip(emp_data, company=company_info, output_dir=output_dir, file_key=str(payslip.id))

        payslip.pdf_file_path = pdf_path
        payslip.pdf_status = 'generated'
        job.status = 'generated'
        db.session.commit()
        beat()
        note_job_success()

    except Exception as e:
        db.session.rollback()
        if JobTimeoutException is not None and isinstance(e, JobTimeoutException):
            # Let RQ mark the whole batch job as timed out. A later retry
            # resets any stale "running" rows for this batch.
            raise
        job = PayslipGenerationJob.query.filter_by(id=job_id).first()
        if job:
            if job.company_id:
                payslip = Payslip.query.filter_by(id=job.payslip_id, company_id=job.company_id).first()
            else:
                # Legacy job row created before company stamping — server-side id
                payslip = db.session.get(Payslip, job.payslip_id)  # tenant-ok: pre-stamping legacy rows only
            job.status = 'failed'
            job.error_message = str(e)[:500]
        else:
            payslip = None
        if payslip:
            payslip.pdf_status = 'failed'
        db.session.commit()
        note_job_failure(job_id, e)


def _batch_jobs(batch_id, company_id=None):
    from payroll_engine.models import PayslipGenerationJob

    query = PayslipGenerationJob.query.filter_by(batch_id=batch_id)
    if company_id is not None:
        query = query.filter_by(company_id=company_id)
    return query.order_by(PayslipGenerationJob.id).all()


def _company_for_batch(batch_id):
    """Resolve the owning company for a batch when the caller did not pass it.

    Background workers have no request tenant context, so the company id is
    resolved once and then passed into every tenant-scoped query.
    """
    from sqlalchemy import text

    from payroll_engine import db

    row = db.session.execute(
        text('SELECT company_id FROM payroll_run WHERE pdf_batch_id = :batch_id'),
        {'batch_id': batch_id},
    ).first()
    return row[0] if row else None


def _reconcile_run_batch(batch_id, company_id=None):
    """Clear `pdf_pending` only after every run payslip has a PDF.

    Called by the worker after processing and by inline fallback routes.
    Stale job rows whose payslip was generated by another path are marked
    generated; the pending flag is driven by the actual payslips.
    """
    from payroll_engine import db
    from payroll_engine.models import PayrollRun, Payslip

    if company_id is None:
        company_id = _company_for_batch(batch_id)
    if company_id is None:
        return

    run = PayrollRun.query.filter_by(company_id=company_id, pdf_batch_id=batch_id).first()
    if run is None:
        return

    jobs = _batch_jobs(batch_id, company_id)
    for job in jobs:
        if job.status == 'generated':
            continue
        payslip = Payslip.query.filter_by(id=job.payslip_id, company_id=company_id).first()
        if payslip is not None and payslip.pdf_status == 'generated':
            job.status = 'generated'
            job.error_message = None

    missing_payslips = (
        Payslip.query.filter_by(payroll_run_id=run.id, company_id=company_id)
        .filter(Payslip.pdf_status != 'generated')
        .count()
    )
    if missing_payslips:
        run.pdf_pending = True
    else:
        run.pdf_pending = False
        run.pdf_batch_id = None
    db.session.commit()


def generate_run_pdfs(batch_id, company_id=None):
    """RQ worker function: generate every outstanding payslip PDF in one batch.

    Issue #161: the whole run is ONE RQ job, so a Render restart cannot
    silently lose part of a batch. Each per-payslip job row is marked
    queued → running → generated/failed as it is processed, and any row
    still queued/running/failed remains visible for a retry.

    Args:
        batch_id: PayslipGenerationJob.batch_id for the run.
        company_id: Owning company id (passed by `enqueue_run_pdfs`; resolved
            from the committed run when an older caller omitted it).
    """
    from payroll_engine import create_app
    from payroll_engine.models import Payslip

    app = create_app()
    with app.app_context():
        if company_id is None:
            company_id = _company_for_batch(batch_id)
        if company_id is None:
            logger.error('generate_run_pdfs batch_id=%s has no owning run', batch_id)
            return
        jobs = _batch_jobs(batch_id, company_id)
        logger.info('generate_run_pdfs batch_id=%s jobs=%s', batch_id, len(jobs))
        for job in jobs:
            if job.status == 'generated':
                payslip = Payslip.query.filter_by(id=job.payslip_id, company_id=company_id).first()
                if (
                    payslip
                    and payslip.pdf_status == 'generated'
                    and payslip.pdf_file_path
                    and os.path.exists(payslip.pdf_file_path)
                ):
                    continue
            try:
                _generate_payslip_pdf(job.id)
            except Exception as exc:
                # RQ's timeout exception must escape so the worker records a
                # failed job. Catch it separately: swallowing it would defeat
                # the batch timeout and leave stale "running" rows forever.
                if JobTimeoutException is not None and isinstance(exc, JobTimeoutException):
                    logger.error('generate_run_pdfs batch_id=%s timed out', batch_id)
                    raise
                # _generate_payslip_pdf stores its own failure; keep the batch
                # going so one bad payslip cannot strand the remaining ones.
                logger.exception('generate_run_pdfs batch_id=%s job_id=%s failed', batch_id, job.id)
        _reconcile_run_batch(batch_id, company_id)
        beat()


def _active_rq_job(queue, batch_id):
    """Return the existing RQ job if it is still active, else None.

    Raises when Redis cannot be queried; callers treat that as unavailable and
    leave the committed batch untouched for a later retry.
    """
    rq_job_id = _rq_job_id(batch_id)
    existing = queue.fetch_job(rq_job_id)
    if existing is None:
        return None
    status = existing.get_status(refresh=True)
    status = getattr(status, 'value', status)
    if str(status).lower() in _ACTIVE_RQ_STATUSES:
        return existing
    return None


@contextlib.contextmanager
def _serialize_run_batch_enqueue(run_id):
    """Serialize one run's PDF batch creation, commit and RQ dispatch.

    Requests and processes must agree who creates the batch and who enqueues
    it: a deterministic RQ job id alone cannot stop two requests from both
    deciding to call `enqueue`. On PostgreSQL a transaction-scoped advisory
    lock on a dedicated connection covers the whole decision, including the
    gap between the database commit and RQ enqueue. That lock stays open while
    the batch rows commit on another connection, so the worker cannot see the
    job before the database records are durable.
    """
    from payroll_engine import db

    if db.engine.dialect.name == 'postgresql':
        from sqlalchemy import text

        lock_connection = db.engine.connect()
        try:
            lock_connection.execute(
                text('SELECT pg_advisory_xact_lock(:namespace, :run_id)'),
                {'namespace': PDF_ENQUEUE_LOCK_NAMESPACE, 'run_id': int(run_id)},
            )
            yield
        finally:
            lock_connection.rollback()
            lock_connection.close()
        return

    # SQLite/local tests: serialize overlapping threads in this process.
    with _LOCAL_ENQUEUE_LOCKS_GUARD:
        lock = _LOCAL_ENQUEUE_LOCKS.setdefault(int(run_id), threading.Lock())
    with lock:
        yield


def enqueue_run_pdfs(run, company_id):
    """Create or resume the run's ONE recoverable PDF batch, then dispatch it.

    The database rows and `run.pdf_batch_id` / `run.pdf_pending` are committed
    before RQ is called. If the process dies after that commit, or Redis is
    down, a retry reuses the same batch and the same job rows. Overlapping
    retries for the same run are serialized across the full commit-and-enqueue
    decision, so they resolve to the same active batch; failed jobs remain
    retryable without duplicate work.

    This function never raises: approval must succeed even when delivery is
    unavailable. The caller can show "Payslips pending, retry".

    Returns:
        BatchDispatch(batch_id, job_count, state)
    """
    from payroll_engine import db
    from payroll_engine.models import PayrollRun, Payslip, PayslipGenerationJob

    if run.company_id != company_id:
        return BatchDispatch(None, 0, 'invalid')
    run_id = run.id
    if run_id is None:
        return BatchDispatch(None, 0, 'invalid')

    with _serialize_run_batch_enqueue(run_id):
        # The caller may have read the run before another request committed.
        # Reload under the lock so the committed batch state is authoritative.
        db.session.expire_all()
        run = PayrollRun.query.filter_by(id=run_id, company_id=company_id).populate_existing().first()
        if run is None:
            return BatchDispatch(None, 0, 'invalid')

        payslips = Payslip.query.filter_by(payroll_run_id=run.id, company_id=company_id).order_by(Payslip.id).all()
        outstanding = [ps for ps in payslips if ps.pdf_status != 'generated']

        if not outstanding:
            run.pdf_pending = False
            run.pdf_batch_id = None
            db.session.commit()
            return BatchDispatch(None, 0, 'complete')

        batch_id = run.pdf_batch_id or str(uuid.uuid4())
        rq_job_id = _rq_job_id(batch_id)

        # Read Redis first. If the batch's job is already active, do not reset
        # running rows or touch the queue: a repeated retry is a no-op.
        queue = _get_queue()
        active_job = None
        if queue is not None:
            try:
                active_job = _active_rq_job(queue, batch_id)
            except Exception:
                logger.error('PDF batch state unavailable batch_id=%s run_id=%s', batch_id, run.id)
                run.pdf_batch_id = batch_id
                run.pdf_pending = True
                db.session.commit()
                return BatchDispatch(batch_id, len(outstanding), 'unavailable')

        if active_job is not None:
            # The enqueuer committed this batch before the job became visible.
            # Do not rewrite the run row here: the worker may be reclaiming it.
            return BatchDispatch(batch_id, len(outstanding), 'active')

        # The worker may have committed completion/failure after our first
        # read but before the RQ status check. Now that no job is active,
        # reload under the lock so a retry never resurrects generated PDFs.
        db.session.expire_all()
        run = PayrollRun.query.filter_by(id=run_id, company_id=company_id).populate_existing().first()
        if run is None:
            return BatchDispatch(None, 0, 'invalid')
        payslips = Payslip.query.filter_by(payroll_run_id=run.id, company_id=company_id).order_by(Payslip.id).all()
        outstanding = [ps for ps in payslips if ps.pdf_status != 'generated']
        if not outstanding:
            run.pdf_pending = False
            run.pdf_batch_id = None
            db.session.commit()
            return BatchDispatch(None, 0, 'complete')
        batch_id = run.pdf_batch_id or batch_id
        rq_job_id = _rq_job_id(batch_id)

        jobs = _batch_jobs(batch_id, company_id)
        jobs_by_payslip = {job.payslip_id: job for job in jobs}
        job_ids = []

        # One row per outstanding payslip. Existing failed/stale rows are reused;
        # retries never add a second row for the same payslip in the same batch.
        for ps in outstanding:
            job = jobs_by_payslip.get(ps.id)
            if job is None:
                job = PayslipGenerationJob(
                    payslip_id=ps.id,
                    company_id=company_id,
                    batch_id=batch_id,
                    status='queued',
                    rq_job_id=rq_job_id,
                )
                db.session.add(job)
                jobs.append(job)
                jobs_by_payslip[ps.id] = job
            else:
                job.status = 'queued'
                job.error_message = None
                job.rq_job_id = rq_job_id
            ps.pdf_status = 'not_generated'
            job_ids.append(job)

        run.pdf_batch_id = batch_id
        run.pdf_pending = True

        # Enqueue-before-commit is forbidden: commit the recoverable batch first.
        db.session.commit()

        if queue is None:
            logger.warning('PDF batch stored but Redis unavailable batch_id=%s run_id=%s', batch_id, run.id)
            return BatchDispatch(batch_id, len(outstanding), 'unavailable')

        # Remove a finished/failed job with the same deterministic id before
        # re-enqueueing; a live job was already returned above.
        existing = None
        try:
            existing = queue.fetch_job(rq_job_id)
        except Exception:
            existing = None
        if existing is not None:
            try:
                existing.delete(remove_from_queue=True)
            except Exception:
                logger.warning('Could not remove stale RQ job batch_id=%s', batch_id)

        try:
            rq_job = queue.enqueue(
                'payroll_engine.tasks.generate_run_pdfs',
                batch_id,
                company_id,
                job_id=rq_job_id,
                job_timeout=PDF_JOB_TIMEOUT,
                result_ttl=PDF_RESULT_TTL,
            )
        except Exception:
            # The batch and its rows are already committed. A later retry will
            # dispatch them again; approval is unaffected.
            logger.error('RQ enqueue failed batch_id=%s run_id=%s', batch_id, run.id)
            return BatchDispatch(batch_id, len(outstanding), 'unavailable')

        for job in job_ids:
            job.rq_job_id = rq_job.id
        db.session.commit()
        logger.info(
            'PDF batch enqueued batch_id=%s run_id=%s jobs=%s rq_job_id=%s',
            batch_id,
            run.id,
            len(job_ids),
            rq_job.id,
        )
        return BatchDispatch(batch_id, len(outstanding), 'enqueued')


def enqueue_batch(run_id, company_id):
    """Legacy direct-enqueue helper retained for callers and tests.

    New application code must use `enqueue_run_pdfs`, which also records the
    run's recoverable batch state. Returns None when RQ is unavailable, to
    preserve the old graceful-fallback contract.
    """
    from payroll_engine.models import PayrollRun

    run = PayrollRun.query.filter_by(id=run_id, company_id=company_id).first()
    if run is None:
        return None
    result = enqueue_run_pdfs(run, company_id)
    if result.state in ('complete', 'unavailable', 'invalid'):
        return None
    return result.batch_id, result.job_count


def get_batch_status(batch_id, company_id):
    """Get aggregate status for a batch of PDF generation jobs.

    Returns dict: {queued: N, running: N, generated: N, failed: N, total: N}

    `company_id` is REQUIRED. Batch IDs are client-supplied and must never
    be trusted alone — we always join through Payslip → PayrollRun →
    company_id to scope the result. P0-A.
    """
    from sqlalchemy import func

    from payroll_engine import db
    from payroll_engine.models import (
        PayrollRun,
        Payslip,
        PayslipGenerationJob,
    )

    rows = (
        db.session.query(PayslipGenerationJob.status, func.count(PayslipGenerationJob.id))
        .join(Payslip, PayslipGenerationJob.payslip_id == Payslip.id)
        .join(PayrollRun, Payslip.payroll_run_id == PayrollRun.id)
        .filter(
            PayslipGenerationJob.batch_id == batch_id,
            PayrollRun.company_id == company_id,
        )
        .group_by(PayslipGenerationJob.status)
        .all()
    )

    counts = {status: count for status, count in rows}
    counts['total'] = sum(counts.values())
    return counts


def get_batch_jobs(batch_id, company_id=None):
    """Get all jobs in a batch with their individual status.

    Args:
        batch_id: Batch UUID.
        company_id: When provided, only jobs whose payslip belongs to this
            company are returned. ALWAYS pass this from request-facing code —
            batch IDs are client-supplied and must never be trusted alone.

    Returns list of dicts with payslip details.
    """
    from payroll_engine.models import PayrollRun, Payslip, PayslipGenerationJob

    query = PayslipGenerationJob.query.filter_by(batch_id=batch_id)
    if company_id is not None:
        query = (
            query.join(Payslip, PayslipGenerationJob.payslip_id == Payslip.id)
            .join(PayrollRun, Payslip.payroll_run_id == PayrollRun.id)
            .filter(PayrollRun.company_id == company_id)
        )
    jobs = query.all()
    results = []
    for job in jobs:
        ps = job.payslip
        emp = ps.employee if ps else None
        results.append(
            {
                'job_id': job.id,
                'payslip_id': job.payslip_id,
                'employee_id': emp.employee_id if emp else None,
                'employee_name': emp.name if emp else None,
                'status': job.status,
                'error_message': job.error_message,
            }
        )
    return results
