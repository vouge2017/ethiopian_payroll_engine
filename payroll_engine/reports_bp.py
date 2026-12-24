"""Reports & compliance blueprint."""

import io
from datetime import UTC, date, datetime
from decimal import ROUND_HALF_UP, Decimal

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required

from payroll_engine import db
from payroll_engine.compliance import compute_compliance_score, get_status_message
from payroll_engine.models import AuditLog, Employee, PayrollRun
from payroll_engine.security import prevent_csv_injection
from payroll_engine.shared import _company_id, create_audit_log, role_required

reports_bp = Blueprint('reports', __name__)


@reports_bp.before_request
@login_required
def _require_company():
    """Ensure user has a company."""
    if current_user.company_id is None:
        return redirect(url_for('main.setup_company'))


@reports_bp.route('/impact')
@role_required('owner', 'accountant')
def impact_calculator():
    """Management impact calculator - see financial impact before deciding."""
    return render_template('impact_calculator.html', year=date.today().year)


def _reports_context(company, selected_run_id=None, *, erca_download_warning=None):
    """Shared context for the Reports page and the ERCA download warning page."""
    total_employees = Employee.query.filter_by(company_id=company.id, is_deleted=False).count()

    # All completed runs for period selector
    all_completed_runs = (
        PayrollRun.query.filter_by(company_id=company.id)
        .filter(PayrollRun.status.in_(('completed', 'locked')))
        .order_by(PayrollRun.run_date.desc())
        .all()
    )

    # Period selection
    selected_run = None
    if selected_run_id:
        selected_run = (
            PayrollRun.query.filter_by(id=selected_run_id, company_id=company.id)
            .filter(PayrollRun.status.in_(('completed', 'locked')))
            .first()
        )
        if not selected_run:
            flash('Payroll run not found.', 'warning')
    if selected_run is None:
        selected_run = all_completed_runs[0] if all_completed_runs else None

    payroll_date_str = selected_run.run_date.isoformat() if selected_run else date.today().isoformat()
    # Issue #133: pass the run's real period start/end (period_end = last day of run's month).
    if selected_run:
        from payroll_engine.compliance import period_bounds

        period_start, period_end = period_bounds(selected_run.run_date)
        payroll_date_str = period_end.isoformat()
    else:
        period_start = period_end = None
    score, status = compute_compliance_score(
        company=company, payroll_date=payroll_date_str, period_start=period_start, period_end=period_end
    )
    status_msg = get_status_message(status)

    from payroll_engine.services.tin_compliance import missing_tin_payslips

    # The approved payslip's frozen TIN decides the warning (#56 rule); a later
    # edit to the employee profile must not add or remove it.
    erca_missing_tin = missing_tin_payslips(selected_run.payslips) if selected_run else []

    from payroll_engine.compliance import get_upcoming_deadlines

    deadlines = get_upcoming_deadlines(
        company=company, payroll_date=payroll_date_str, period_start=period_start, period_end=period_end
    )

    # Trust Layer: Filing Progress
    from payroll_engine.services.trust import get_filing_progress

    filing_progress = get_filing_progress(company.id)

    return {
        'company': company,
        'compliance_score': score,
        'compliance_status': status,
        'status_message': status_msg,
        'total_employees': total_employees,
        'last_run': selected_run,
        'all_completed_runs': all_completed_runs,
        'selected_run': selected_run,
        'selected_run_id': selected_run_id,
        'deadlines': deadlines,
        'year': date.today().year,
        'filing_progress': filing_progress,
        'erca_missing_tin': erca_missing_tin,
        'erca_download_warning': erca_download_warning,
    }


@reports_bp.route('/reports')
@role_required('owner', 'accountant')
def reports():
    """Compliance and summary reports."""
    context = _reports_context(current_user.company, request.args.get('run_id', type=int))
    return render_template('reports.html', **context)


@reports_bp.route('/audit-log')
@role_required('owner', 'accountant')
def audit_log():
    """View the append-only audit trail for this company."""
    page = request.args.get('page', 1, type=int)
    pagination = (
        AuditLog.query.filter_by(company_id=_company_id())
        .order_by(AuditLog.timestamp.desc())
        .paginate(page=page, per_page=50, error_out=False)
    )
    return render_template('audit_log.html', logs=pagination.items, pagination=pagination, year=date.today().year)


@reports_bp.route('/reports/erca/<int:run_id>')
@role_required('owner', 'accountant')
def download_erca_report(run_id):
    """Download ERCA tax filing report for a payroll run."""
    from payroll_engine.reports import generate_erca_report

    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()
    if run.status not in ('completed', 'locked'):
        flash('Can only generate reports for completed or locked payroll runs.', 'warning')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run_id))

    from payroll_engine.services.tin_compliance import missing_tin_payslips

    company = current_user.company
    missing_tin = missing_tin_payslips(run.payslips)
    # The download response is a file, so a flash would only surface on a later
    # page (if at all). A warning page names the frozen-TIN gaps at download
    # time; the Reports-page link carries confirmed=1 because the same notice is
    # already rendered next to that link. The export is never blocked.
    if missing_tin and request.args.get('confirmed') != '1':
        context = _reports_context(company, run.id, erca_download_warning=run)
        return render_template('reports.html', **context)

    period = run.run_date.strftime('%B %Y')
    report_bytes = generate_erca_report(run.payslips, company.name, period, company=company)

    return send_file(
        io.BytesIO(report_bytes),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'ERCA_{company.name}_{period.replace(" ", "_")}.xlsx',
    )


@reports_bp.route('/reports/pension/<int:run_id>')
@role_required('owner', 'accountant')
def download_pension_report(run_id):
    """Download pension contribution report for a payroll run."""
    from payroll_engine.reports import generate_pension_report

    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()
    if run.status not in ('completed', 'locked'):
        flash('Can only generate reports for completed or locked payroll runs.', 'warning')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run_id))

    company = current_user.company
    period = run.run_date.strftime('%B %Y')
    report_bytes = generate_pension_report(run.payslips, company.name, period)

    return send_file(
        io.BytesIO(report_bytes),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'Pension_{company.name}_{period.replace(" ", "_")}.xlsx',
    )


@reports_bp.route('/reports/yearly/<int:year>')
@role_required('owner', 'accountant')
def download_yearly_summary(year):
    """Download year-end tax/pension summary for a given year."""
    from payroll_engine.reports import generate_yearly_summary

    company = current_user.company
    start = date(year, 1, 1)
    end = date(year, 12, 31)
    runs = PayrollRun.query.filter(
        PayrollRun.company_id == company.id,
        PayrollRun.status.in_(('completed', 'locked')),
        PayrollRun.run_date >= start,
        PayrollRun.run_date <= end,
    ).all()
    if not runs:
        flash(f'No completed payroll runs found for {year}.', 'warning')
        return redirect(url_for('reports.reports'))

    payslips = []
    for run in runs:
        payslips.extend(run.payslips)

    report_bytes = generate_yearly_summary(payslips, company.name, year)

    return send_file(
        io.BytesIO(report_bytes),
        mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        as_attachment=True,
        download_name=f'YearlySummary_{company.name}_{year}.xlsx',
    )


def _render_bank_file_error(run, message):
    """Show a bank file failure on the disbursement page instead of redirecting."""
    return render_template(
        'disbursement_progress.html',
        run=run,
        employees=[],
        total_net=Decimal('0.00'),
        bank_summary=[],
        payment_error=message,
    )


_UNKNOWN_BANK_CHANNEL = 'unknown'


def _audit_bank_channel(bank, employees_data):
    """Return the recognised channel the file was built for, or ``unknown``.

    The request value is never recorded as-is: an unrecognised bank name, a bare
    account number or an empty value must not make the audit claim a channel
    that was not used.
    """
    from payroll_engine.bank_file import ACCOUNT_PATTERNS, payment_channel

    # bank_file_rows() filters every generated row to the requested channel, so
    # a non-empty file has exactly one recognised channel.
    channels = {payment_channel(row['bank']) for row in employees_data}
    if len(channels) == 1:
        channel = channels.pop()
        return channel if channel in ACCOUNT_PATTERNS else _UNKNOWN_BANK_CHANNEL
    if not channels and bank in ACCOUNT_PATTERNS:
        return bank
    return _UNKNOWN_BANK_CHANNEL


def _audit_bank_file_completion(response, *, company_id, user_id, details):
    """Record the bank-file audit once the server consumes the full body.

    A partial (206) response is returned unchanged: a range request did not
    deliver the whole file, so it is not a download completion. For a full 200
    response the row is written after the last chunk has been yielded. That
    means the WSGI server exhausted the response body; it is not proof that the
    client received the file.

    A failed audit write is logged with the ``AUDIT_FAILURE`` marker and never
    withholds the already-generated file. The callback runs with its own
    application context rather than ``stream_with_context`` so that a response
    closed late (client disconnect or garbage collection) can never pop another
    request's context.
    """
    if response.status_code != 200:
        return response

    body = response.response
    app = current_app._get_current_object()
    audit_details = dict(details)
    request_id = getattr(g, 'request_id', None)
    if request_id:
        audit_details['request_id'] = request_id

    def _audit_when_consumed():
        yield from body
        with app.app_context():
            try:
                create_audit_log(
                    company_id=company_id,
                    user_id=user_id,
                    action='bank_file_downloaded',
                    details=audit_details,
                )
                db.session.commit()
            except Exception:
                app.logger.exception(
                    'AUDIT_FAILURE bank_file_downloaded was not recorded '
                    '(run_id=%s, company_id=%s, user_id=%s, bank=%s, format=%s, request_id=%s); '
                    'the full response body was already consumed',
                    audit_details.get('run_id'),
                    company_id,
                    user_id,
                    audit_details.get('bank'),
                    audit_details.get('format'),
                    request_id,
                )
                try:
                    db.session.rollback()
                except Exception:
                    app.logger.exception('AUDIT_FAILURE bank_file_downloaded rollback also failed')

    response.response = _audit_when_consumed()
    response.direct_passthrough = False
    return response


@reports_bp.route('/reports/bank/<int:run_id>')
@role_required('owner', 'accountant')
def download_bank_file(run_id):
    """Download bank transfer file for a payroll run."""
    from payroll_engine.bank_file import bank_file_rows, generate_csv, generate_xlsx, validate_payroll_for_bank

    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()
    if run.status not in ('completed', 'locked'):
        flash('Can only generate bank files for completed or locked payroll runs.', 'warning')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run_id))

    company = current_user.company
    period = run.run_date.strftime('%B %Y')

    fmt = request.args.get('format', 'xlsx')
    # Match bank_file_rows(): the channel the file is actually built for is the
    # stripped, lower-cased request value, not the raw query string.
    bank = (request.args.get('bank', 'cbe') or '').strip().lower()
    narrative = request.args.get('narrative', 'id_name')
    custom_narrative = request.args.get('custom_narrative', None)
    decimals = int(request.args.get('decimals', '2'))

    try:
        employees_data = bank_file_rows(run.payslips, bank)
    except ValueError as exc:
        return _render_bank_file_error(run, str(exc))

    previous_payslips = {}
    last_run = (
        PayrollRun.query.filter_by(company_id=_company_id(), status='completed')
        .order_by(PayrollRun.run_date.desc())
        .first()
    )
    if last_run and last_run.id != run.id:
        for p in last_run.payslips:
            emp = p.employee
            previous_payslips[emp.employee_id] = {
                'bank': emp.bank_or_telebirr or '',
                'net': p.net_pay,
            }

    errors = validate_payroll_for_bank(employees_data, previous_payslips=previous_payslips)
    blocks = [e for e in errors if e.get('severity') == 'BLOCK']
    if blocks:
        error_summary = '; '.join([f'{e["name"]}: {e["error"]}' for e in blocks[:3]])
        return _render_bank_file_error(run, f'Bank file has validation errors: {error_summary}')
    flags = [e for e in errors if e.get('severity') == 'FLAG']
    if flags:
        for flag in flags:
            flash(f'Warning: {flag["name"]} — {flag["error"]}', 'warning')

    if fmt == 'csv':
        file_bytes = generate_csv(
            employees_data,
            bank=bank,
            company_name=company.name,
            period=period,
            narrative_template=narrative,
            custom_narrative=custom_narrative,
            decimals=decimals,
        )
        mimetype = 'text/csv'
        filename = f'BankTransfer_{company.name}_{period.replace(" ", "_")}.csv'
        produced_format = 'csv'
    else:
        file_bytes = generate_xlsx(
            employees_data,
            bank=bank,
            company_name=company.name,
            period=period,
            narrative_template=narrative,
            custom_narrative=custom_narrative,
            decimals=decimals,
        )
        mimetype = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        filename = f'BankTransfer_{company.name}_{period.replace(" ", "_")}.xlsx'
        produced_format = 'xlsx'

    response = send_file(io.BytesIO(file_bytes), mimetype=mimetype, as_attachment=True, download_name=filename)
    return _audit_bank_file_completion(
        response,
        company_id=_company_id(),
        user_id=current_user.id,
        details={
            'run_id': run.id,
            'bank': _audit_bank_channel(bank, employees_data),
            'format': produced_format,
            'employee_count': len(employees_data),
        },
    )


@reports_bp.route('/reports/export/leave-balances')
@login_required
@role_required('owner', 'accountant')
def export_leave_balances():
    """Export leave balances for all employees as CSV."""
    import csv
    import io

    from flask import send_file

    from payroll_engine.models import Employee, LeaveBalance

    employees = Employee.query.filter_by(company_id=_company_id(), is_deleted=False).order_by(Employee.name).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Employee ID', 'Name', 'Leave Type', 'Balance (days)'])

    for emp in employees:
        balances = LeaveBalance.query.filter_by(employee_id=emp.id, company_id=_company_id()).all()
        if balances:
            for b in balances:
                writer.writerow(
                    [
                        prevent_csv_injection(emp.employee_id or ''),
                        prevent_csv_injection(emp.name or ''),
                        prevent_csv_injection(b.leave_type or ''),
                        str(b.remaining),
                    ]
                )
        else:
            writer.writerow(
                [
                    prevent_csv_injection(emp.employee_id or ''),
                    prevent_csv_injection(emp.name or ''),
                    'N/A',
                    '0',
                ]
            )

    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'leave_balances_{date.today().isoformat()}.csv',
    )


@reports_bp.route('/reports/export/audit-log')
@login_required
@role_required('owner')
def export_audit_log():
    """Export audit log as CSV."""
    import csv
    import io

    from flask import send_file

    from payroll_engine.models import AuditLog

    logs = AuditLog.query.filter_by(company_id=_company_id()).order_by(AuditLog.timestamp.desc()).limit(1000).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(['Timestamp', 'User ID', 'Action', 'Details'])

    for log in logs:
        writer.writerow(
            [
                prevent_csv_injection(log.timestamp.isoformat() if log.timestamp else ''),
                log.user_id,
                prevent_csv_injection(log.action or ''),
                prevent_csv_injection(str(log.details) if log.details else ''),
            ]
        )

    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'audit_log_{date.today().isoformat()}.csv',
    )


# --- Filing History ---


@reports_bp.route('/filing-history')
@login_required
@role_required('owner', 'accountant')
def filing_history():
    """Show compliance filing history — when ERCA/pension/PSSA were filed."""
    from payroll_engine.models import FilingRecord

    records = (
        FilingRecord.query.filter_by(company_id=_company_id()).order_by(FilingRecord.filed_at.desc()).limit(50).all()
    )
    return render_template('filing_history.html', records=records)


@reports_bp.route('/filing-history/mark', methods=['POST'])
@login_required
@role_required('owner', 'accountant')
def mark_filed():
    """Mark a compliance filing as done."""
    from payroll_engine.models import FilingRecord

    filing_type = request.form.get('filing_type', '').strip()
    period = request.form.get('period', '').strip()
    confirmation = request.form.get('confirmation_number', '').strip() or None
    notes = request.form.get('notes', '').strip() or None

    if filing_type not in ('erca', 'pension'):
        flash('Invalid filing type.', 'danger')
        return redirect(url_for('reports.filing_history'))

    if not period:
        flash('Period is required (e.g. 2026-07).', 'danger')
        return redirect(url_for('reports.filing_history'))

    existing = FilingRecord.query.filter_by(company_id=_company_id(), filing_type=filing_type, period=period).first()
    if existing:
        existing.confirmation_number = confirmation or existing.confirmation_number
        existing.notes = notes or existing.notes
        existing.filed_at = datetime.now(UTC)
        existing.filed_by = current_user.id
        db.session.commit()
        flash(f'Updated {filing_type.upper()} filing for {period}.', 'success')
    else:
        record = FilingRecord(
            company_id=_company_id(),
            filing_type=filing_type,
            period=period,
            filed_by=current_user.id,
            confirmation_number=confirmation,
            notes=notes,
        )
        db.session.add(record)
        db.session.commit()
        flash(f'Marked {filing_type.upper()} filing for {period} as done.', 'success')

    # Log in audit trail
    log = AuditLog(
        company_id=_company_id(),
        user_id=current_user.id,
        action='filing_marked',
        details={'filing_type': filing_type, 'period': period, 'confirmation': confirmation},
    )
    db.session.add(log)
    db.session.commit()

    return redirect(url_for('reports.filing_history'))


# ─── Analytics Reports ────────────────────────────────────────────────────────


@reports_bp.route('/reports/analytics')
@role_required('owner', 'accountant')
def analytics():
    """Analytics dashboard with department costs, overtime, leave, headcount."""
    from payroll_engine.models import Leave, LeaveBalance, OvertimeEntry, Payslip

    company = current_user.company
    cid = company.id
    year = request.args.get('year', date.today().year, type=int)
    Q = Decimal('0.01')

    # Get all completed/locked runs for the year
    runs = (
        PayrollRun.query.filter(
            PayrollRun.company_id == cid,
            PayrollRun.status.in_(('completed', 'locked')),
            db.extract('year', PayrollRun.run_date) == year,
        )
        .order_by(PayrollRun.run_date)
        .all()
    )

    run_ids = [r.id for r in runs]

    # ── Department Cost Analysis (single query) ──
    dept_costs = {}
    if run_ids:
        payslips = Payslip.query.filter(Payslip.payroll_run_id.in_(run_ids), Payslip.company_id == _company_id()).all()
        for ps in payslips:
            emp = ps.employee
            dept = emp.department or 'Unassigned'
            if dept not in dept_costs:
                dept_costs[dept] = {
                    'gross': Decimal('0'),
                    'tax': Decimal('0'),
                    'pension': Decimal('0'),
                    'net': Decimal('0'),
                    'count': 0,
                }
            dept_costs[dept]['gross'] = (dept_costs[dept]['gross'] + (ps.gross_salary or 0)).quantize(
                Q, rounding=ROUND_HALF_UP
            )
            dept_costs[dept]['tax'] = (dept_costs[dept]['tax'] + (ps.tax or 0)).quantize(Q, rounding=ROUND_HALF_UP)
            dept_costs[dept]['pension'] = (dept_costs[dept]['pension'] + (ps.employee_pension or 0)).quantize(
                Q, rounding=ROUND_HALF_UP
            )
            dept_costs[dept]['net'] = (dept_costs[dept]['net'] + (ps.net_pay or 0)).quantize(Q, rounding=ROUND_HALF_UP)
            dept_costs[dept]['count'] += 1
        for d in dept_costs.values():
            d['avg'] = (d['gross'] / d['count']).quantize(Q, rounding=ROUND_HALF_UP) if d['count'] else Decimal('0.00')

    # ── Overtime Analysis (single query for entire year) ──
    overtime_by_month = {}
    if runs:
        first_date = runs[0].run_date
        last_date = runs[-1].run_date
        ot_entries = OvertimeEntry.query.filter(
            OvertimeEntry.company_id == cid,
            OvertimeEntry.date >= first_date.replace(day=1),
            OvertimeEntry.date <= last_date,
        ).all()
        # Group by month in Python
        for e in ot_entries:
            month_key = e.date.strftime('%Y-%m')
            if month_key not in overtime_by_month:
                overtime_by_month[month_key] = {'hours': Decimal('0'), 'employees': set()}
            overtime_by_month[month_key]['hours'] = (overtime_by_month[month_key]['hours'] + (e.hours or 0)).quantize(
                Q, rounding=ROUND_HALF_UP
            )
            overtime_by_month[month_key]['employees'].add(e.employee_id)
        # Convert sets to counts
        for v in overtime_by_month.values():
            v['employees'] = len(v['employees'])

    # ── Leave Utilization (single query for entire year) ──
    employees = Employee.query.filter_by(company_id=cid, is_deleted=False).all()
    emp_ids = [e.id for e in employees]
    {e.id: e for e in employees}

    approved_leaves = (
        Leave.query.filter(
            Leave.company_id == cid,
            Leave.employee_id.in_(emp_ids),
            Leave.status == 'approved',
            db.extract('year', Leave.start_date) == year,
        ).all()
        if emp_ids
        else []
    )

    leave_days_by_emp = {}
    for l in approved_leaves:
        leave_days_by_emp[l.employee_id] = leave_days_by_emp.get(l.employee_id, 0) + (l.days_requested or 0)

    leave_balances = LeaveBalance.query.filter(
        LeaveBalance.company_id == cid,
        LeaveBalance.year == year,
    ).all()
    balance_by_emp = {}
    for lb in leave_balances:
        balance_by_emp[lb.employee_id] = balance_by_emp.get(lb.employee_id, 0) + (lb.entitled or 0)

    leave_data = []
    for emp in employees:
        leave_data.append(
            {
                'name': emp.name,
                'department': emp.department or 'Unassigned',
                'days_taken': leave_days_by_emp.get(emp.id, 0),
                'balance': balance_by_emp.get(emp.id, 0),
            }
        )

    # ── Headcount (count payslips per month in Python) ──
    headcount_by_month = {}
    if run_ids:
        all_payslips = Payslip.query.filter(
            Payslip.payroll_run_id.in_(run_ids), Payslip.company_id == _company_id()
        ).all()
        run_map = {r.id: r.run_date.strftime('%Y-%m') for r in runs}
        for ps in all_payslips:
            month_key = run_map.get(ps.payroll_run_id)
            if month_key:
                headcount_by_month[month_key] = headcount_by_month.get(month_key, 0) + 1

    # ── Year options ──
    years = (
        db.session.query(db.func.distinct(db.extract('year', PayrollRun.run_date)))
        .filter(PayrollRun.company_id == cid)
        .all()
    )
    available_years = sorted([int(y[0]) for y in years if y[0]], reverse=True)
    if not available_years:
        available_years = [date.today().year]

    return render_template(
        'analytics.html',
        year=year,
        available_years=available_years,
        dept_costs=dept_costs,
        overtime_by_month=overtime_by_month,
        leave_data=leave_data,
        headcount_by_month=headcount_by_month,
        runs=runs,
    )


@reports_bp.route('/reports/analytics/export')
@login_required
@role_required('owner', 'accountant')
def export_analytics():
    """Export analytics data as CSV (department costs + overtime + leave)."""
    import csv
    import io

    from flask import send_file

    from payroll_engine.models import Leave, LeaveBalance, OvertimeEntry, Payslip

    company = current_user.company
    cid = company.id
    year = request.args.get('year', date.today().year, type=int)
    Q = Decimal('0.01')

    runs = (
        PayrollRun.query.filter(
            PayrollRun.company_id == cid,
            PayrollRun.status.in_(('completed', 'locked')),
            db.extract('year', PayrollRun.run_date) == year,
        )
        .order_by(PayrollRun.run_date)
        .all()
    )
    run_ids = [r.id for r in runs]

    output = io.StringIO()
    writer = csv.writer(output)

    # ── Department Costs ──
    writer.writerow(['DEPARTMENT COSTS'])
    writer.writerow(['Department', 'Employees', 'Gross (ETB)', 'Tax (ETB)', 'Pension (ETB)', 'Net (ETB)', 'Avg Gross'])
    if run_ids:
        payslips = Payslip.query.filter(Payslip.payroll_run_id.in_(run_ids), Payslip.company_id == _company_id()).all()
        dept_costs = {}
        for ps in payslips:
            emp = ps.employee
            dept = emp.department or 'Unassigned'
            if dept not in dept_costs:
                dept_costs[dept] = {
                    'gross': Decimal('0'),
                    'tax': Decimal('0'),
                    'pension': Decimal('0'),
                    'net': Decimal('0'),
                    'count': 0,
                }
            dept_costs[dept]['gross'] = (dept_costs[dept]['gross'] + (ps.gross_salary or 0)).quantize(
                Q, rounding=ROUND_HALF_UP
            )
            dept_costs[dept]['tax'] = (dept_costs[dept]['tax'] + (ps.tax or 0)).quantize(Q, rounding=ROUND_HALF_UP)
            dept_costs[dept]['pension'] = (dept_costs[dept]['pension'] + (ps.employee_pension or 0)).quantize(
                Q, rounding=ROUND_HALF_UP
            )
            dept_costs[dept]['net'] = (dept_costs[dept]['net'] + (ps.net_pay or 0)).quantize(Q, rounding=ROUND_HALF_UP)
            dept_costs[dept]['count'] += 1
        for dept, d in sorted(dept_costs.items()):
            avg = (d['gross'] / d['count']).quantize(Q, rounding=ROUND_HALF_UP) if d['count'] else Decimal('0.00')
            writer.writerow(
                [
                    prevent_csv_injection(dept),
                    d['count'],
                    f'{d["gross"]:.2f}',
                    f'{d["tax"]:.2f}',
                    f'{d["pension"]:.2f}',
                    f'{d["net"]:.2f}',
                    f'{avg:.2f}',
                ]
            )

    writer.writerow([])

    # ── Overtime by Month ──
    writer.writerow(['OVERTIME BY MONTH'])
    writer.writerow(['Month', 'Employees', 'Hours', 'Status'])
    if runs:
        first_date = runs[0].run_date
        last_date = runs[-1].run_date
        ot_entries = OvertimeEntry.query.filter(
            OvertimeEntry.company_id == cid,
            OvertimeEntry.date >= first_date.replace(day=1),
            OvertimeEntry.date <= last_date,
        ).all()
        overtime_by_month = {}
        for e in ot_entries:
            month_key = e.date.strftime('%Y-%m')
            if month_key not in overtime_by_month:
                overtime_by_month[month_key] = {'hours': Decimal('0'), 'employees': set()}
            overtime_by_month[month_key]['hours'] = (overtime_by_month[month_key]['hours'] + (e.hours or 0)).quantize(
                Q, rounding=ROUND_HALF_UP
            )
            overtime_by_month[month_key]['employees'].add(e.employee_id)
        for month_key in sorted(overtime_by_month.keys()):
            d = overtime_by_month[month_key]
            hours = d['hours']
            status = 'Over limit' if hours > 100 else 'Near limit' if hours > 80 else 'OK'
            writer.writerow([prevent_csv_injection(month_key), len(d['employees']), f'{hours:.1f}', status])

    writer.writerow([])

    # ── Leave Utilization ──
    writer.writerow(['LEAVE UTILIZATION'])
    writer.writerow(['Employee', 'Department', 'Days Taken', 'Balance'])
    employees = Employee.query.filter_by(company_id=cid, is_deleted=False).all()
    emp_ids = [e.id for e in employees]
    if emp_ids:
        approved_leaves = Leave.query.filter(
            Leave.company_id == cid,
            Leave.employee_id.in_(emp_ids),
            Leave.status == 'approved',
            db.extract('year', Leave.start_date) == year,
        ).all()
        leave_days = {}
        for l in approved_leaves:
            leave_days[l.employee_id] = leave_days.get(l.employee_id, 0) + (l.days_requested or 0)
        balances = LeaveBalance.query.filter(LeaveBalance.company_id == cid, LeaveBalance.year == year).all()
        balance_map = {lb.employee_id: lb.entitled or 0 for lb in balances}
        for emp in sorted(employees, key=lambda e: e.name):
            taken = leave_days.get(emp.id, 0)
            bal = balance_map.get(emp.id, 0)
            writer.writerow(
                [
                    prevent_csv_injection(emp.name or ''),
                    prevent_csv_injection(emp.department or 'Unassigned'),
                    taken,
                    bal,
                ]
            )

    output.seek(0)
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=f'analytics_{year}.csv',
    )


@reports_bp.route('/compare')
@role_required('owner', 'accountant')
def payroll_comparison():
    """Compare two payroll runs side by side."""
    company_id = _company_id()

    # Get all completed runs
    runs = (
        PayrollRun.query.filter_by(company_id=company_id, status='completed').order_by(PayrollRun.run_date.desc()).all()
    )

    if len(runs) < 2:
        return render_template(
            'payroll_comparison.html', runs=runs, run_a=None, run_b=None, comparison=None, needs_two=True
        )

    # Get selected runs or default to latest two
    run_a_id = request.args.get('run_a', runs[1].id, type=int)
    run_b_id = request.args.get('run_b', runs[0].id, type=int)

    run_a = PayrollRun.query.filter_by(id=run_a_id, company_id=company_id).first()
    run_b = PayrollRun.query.filter_by(id=run_b_id, company_id=company_id).first()

    if not run_a or not run_b:
        flash('Payroll run not found.', 'warning')
        return redirect(url_for('reports.reports'))

    from payroll_engine.models import Payslip

    # Get payslips for both runs
    payslips_a = Payslip.query.filter_by(payroll_run_id=run_a.id, company_id=run_a.company_id).all()
    payslips_b = Payslip.query.filter_by(payroll_run_id=run_b.id, company_id=run_b.company_id).all()

    # Build employee-level comparison
    from payroll_engine.models import Employee

    emp_map = {}
    for ps in payslips_a:
        emp = Employee.query.filter_by(id=ps.employee_id, company_id=run_a.company_id).first()
        if emp:
            emp_map[ps.employee_id] = {
                'name': emp.name,
                'emp_id': emp.employee_id,
                'department': emp.department or '',
                'a_gross': ps.gross_salary or 0,
                'a_tax': ps.tax or 0,
                'a_pension': ps.employee_pension or 0,
                'a_net': ps.net_pay or 0,
                'b_gross': 0,
                'b_tax': 0,
                'b_pension': 0,
                'b_net': 0,
            }

    for ps in payslips_b:
        if ps.employee_id in emp_map:
            emp_map[ps.employee_id]['b_gross'] = ps.gross_salary or 0
            emp_map[ps.employee_id]['b_tax'] = ps.tax or 0
            emp_map[ps.employee_id]['b_pension'] = ps.employee_pension or 0
            emp_map[ps.employee_id]['b_net'] = ps.net_pay or 0
        else:
            emp = Employee.query.filter_by(id=ps.employee_id, company_id=run_b.company_id).first()
            if emp:
                emp_map[ps.employee_id] = {
                    'name': emp.name,
                    'emp_id': emp.employee_id,
                    'department': emp.department or '',
                    'a_gross': 0,
                    'a_tax': 0,
                    'a_pension': 0,
                    'a_net': 0,
                    'b_gross': ps.gross_salary or 0,
                    'b_tax': ps.tax or 0,
                    'b_pension': ps.employee_pension or 0,
                    'b_net': ps.net_pay or 0,
                }

    # Calculate totals
    totals = {
        'a_gross': sum(e['a_gross'] for e in emp_map.values()),
        'a_tax': sum(e['a_tax'] for e in emp_map.values()),
        'a_pension': sum(e['a_pension'] for e in emp_map.values()),
        'a_net': sum(e['a_net'] for e in emp_map.values()),
        'b_gross': sum(e['b_gross'] for e in emp_map.values()),
        'b_tax': sum(e['b_tax'] for e in emp_map.values()),
        'b_pension': sum(e['b_pension'] for e in emp_map.values()),
        'b_net': sum(e['b_net'] for e in emp_map.values()),
    }
    totals['gross_change'] = totals['b_gross'] - totals['a_gross']
    totals['tax_change'] = totals['b_tax'] - totals['a_tax']
    totals['net_change'] = totals['b_net'] - totals['a_net']
    totals['headcount_a'] = len(payslips_a)
    totals['headcount_b'] = len(payslips_b)
    totals['headcount_change'] = totals['headcount_b'] - totals['headcount_a']

    if totals['a_gross'] > 0:
        totals['gross_change_pct'] = totals['gross_change'] / totals['a_gross'] * 100
    else:
        totals['gross_change_pct'] = 0

    # Employee list sorted by change
    employees = sorted(emp_map.values(), key=lambda e: abs(e['b_net'] - e['a_net']), reverse=True)

    return render_template(
        'payroll_comparison.html',
        runs=runs,
        run_a=run_a,
        run_b=run_b,
        employees=employees,
        totals=totals,
        needs_two=False,
    )
