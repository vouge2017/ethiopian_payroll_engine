"""Payroll blueprint: upload, validation, approval, payslips, register, runs."""

import csv
import io
import logging
import os
import uuid
import zipfile
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    jsonify,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError
from werkzeug.utils import secure_filename

from payroll_engine import db, limiter, trust_cache

# Trust Architecture components
from payroll_engine.change_summary import compute_change_summary
from payroll_engine.cockpit import build_cockpit
from payroll_engine.cockpits import build_role_cockpit
from payroll_engine.constants import COMPANY_TEMPLATE_ITEM_KEYS, SYSTEM_ITEM_KEYS
from payroll_engine.dashboard_api import get_dashboard_data
from payroll_engine.ethiopian_calendar import format_ethiopian_period
from payroll_engine.evidence import collect_evidence
from payroll_engine.exceptions import classify_exceptions
from payroll_engine.filing_workspace import build_filing_workspace
from payroll_engine.idempotency import idempotent
from payroll_engine.models import (
    AuditLog,
    Company,
    Employee,
    OvertimeEntry,
    PayrollDraft,
    PayrollPreview,
    PayrollRun,
    PayrollValidationResult,
    Payslip,
    User,
)
from payroll_engine.narrative import generate_narrative
from payroll_engine.payroll import calculate_payroll
from payroll_engine.pdf import _ensure_pdf, pdf_bytes_are_readable, pdf_file_is_readable
from payroll_engine.security import log_and_flash_error, prevent_csv_injection
from payroll_engine.services.payroll_workflow import (
    ConflictingEmployeeIdColumnsError,
    UnrecognisedPayrollColumnError,
    build_period_string,
    check_csv_row_limit,
    check_duplicate_period,
    create_payroll_run,
    csv_review_unsupported_reason,
    get_previous_payslips,
    parse_and_calculate_payroll,
    worksheet_fact_reasons,
)
from payroll_engine.services.salary_changes import SALARY_REASONS
from payroll_engine.services.start_date_eligibility import month_end
from payroll_engine.validation import get_summary, validate_payroll_data

payroll_bp = Blueprint('payroll', __name__)

# Import shared helpers (single source of truth — no duplicates)
import contextlib

from payroll_engine.shared import (
    _company_id,
    create_audit_log,
    get_or_create_company_membership,
    role_required,
)

# ──────────────────────────────────────────────────────────────────────
# Payroll Wizard API Endpoints
# ──────────────────────────────────────────────────────────────────────


@payroll_bp.route('/payroll/api/last-run')
@login_required
@role_required('owner', 'accountant')
def api_last_run():
    """Build the 'Use Last Payroll' preview from the CURRENT employee records.

    Issue #202: offer the active employees eligible for the new pay period —
    including new hires, never deleted employees or future hires — with their
    current basic pay, allowances and bank account, never the previous run's
    figures. People who were not in the previous run are flagged as new.
    A locked run counts as the previous payroll as well as a completed one.

    When a payroll fact applies that this simple review cannot include
    (loans or deductions, approved sick or unpaid leave, other pay items,
    daily workers) the request is refused with a clear message pointing at
    the monthly worksheet, so the preview never shows an amount that
    approval would not pay.
    """
    from sqlalchemy import or_

    from payroll_engine.models import EmployeeAllowance, EmployeeDeduction
    from payroll_engine.models_payroll_elements import PayItemClassification, PayrollItemAssignment
    from payroll_engine.services.payroll_workflow import approved_leave_reasons
    from payroll_engine.services.start_date_eligibility import (
        no_eligible_message,
        partition_employees,
    )

    company_id = _company_id()

    # The latest completed OR locked run counts as the previous payroll.
    last_run = (
        PayrollRun.query.filter_by(company_id=company_id)
        .filter(PayrollRun.status.in_(['completed', 'locked']))
        .order_by(PayrollRun.run_date.desc(), PayrollRun.id.desc())
        .first()
    )
    if not last_run:
        return jsonify({'ok': False, 'error': 'No previous payroll run found.'}), 404

    # Who was paid in that run? Payslips, plus the draft rows a completed
    # worksheet run retains. Used ONLY to flag new people — never amounts.
    prior_codes = set()
    for payslip in last_run.payslips:
        if payslip.employee is not None:
            prior_codes.add(payslip.employee.employee_id)
    prior_draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=last_run.id).first()
    for row in prior_draft.employee_data if prior_draft else []:
        code = str(row.get('id') or row.get('employee_id') or '').strip()
        if code:
            prior_codes.add(code)

    # Offer the active employees eligible for the new pay period.
    period_end = month_end(date.today())
    employees = Employee.query.filter_by(company_id=company_id, is_deleted=False).order_by(Employee.id).all()
    eligible, excluded_employees = partition_employees(employees, period_end)
    if not eligible:
        return jsonify(
            {
                'ok': False,
                'error': no_eligible_message(excluded_employees),
                'excluded_employees': excluded_employees,
            }
        ), 400

    # Refuse when a fact applies that this simple review cannot include;
    # approval must never pay something the preview did not show.
    payroll_date = date.today()
    by_pk = {employee.id: employee for employee in eligible}
    unsupported: dict[str, set[str]] = {}

    def _flag(employee, fact):
        unsupported.setdefault(employee.employee_id, set()).add(fact)

    employee_ids = [employee.id for employee in eligible]

    for deduction in EmployeeDeduction.query.filter(
        EmployeeDeduction.company_id == company_id,
        EmployeeDeduction.employee_id.in_(employee_ids),
        EmployeeDeduction.is_active.is_(True),
    ).all():
        if deduction.tracking_mode == 'date_bounded' and deduction.end_date and deduction.end_date < payroll_date:
            continue
        if (
            deduction.tracking_mode == 'declining'
            and deduction.remaining_balance is not None
            and deduction.remaining_balance <= 0
        ):
            continue
        _flag(by_pk[deduction.employee_id], 'active deductions')

    assignments = PayrollItemAssignment.query.filter(
        PayrollItemAssignment.company_id == company_id,
        PayrollItemAssignment.employee_id.in_(employee_ids),
        PayrollItemAssignment.is_active.is_(True),
        or_(
            PayrollItemAssignment.effective_date.is_(None),
            PayrollItemAssignment.effective_date <= payroll_date,
        ),
        or_(PayrollItemAssignment.end_date.is_(None), PayrollItemAssignment.end_date >= payroll_date),
    ).all()
    mirrored_keys = (SYSTEM_ITEM_KEYS.BASIC_SALARY.value, COMPANY_TEMPLATE_ITEM_KEYS.GENERAL_ALLOWANCE.value)
    mirrored_counts: dict[int, dict[str, int]] = {}
    for assignment in assignments:
        employee = by_pk.get(assignment.employee_id)
        item_type = assignment.item_type
        if employee is None or item_type is None:
            continue
        if item_type.key in mirrored_keys:
            # basic_salary and the general allowance are mirrored from the
            # employee record at approval, so they are supported — unless
            # there are two active rows of the same kind, which approval
            # would refuse; refuse here with the same clarity.
            counts = mirrored_counts.setdefault(assignment.employee_id, {})
            counts[item_type.key] = counts.get(item_type.key, 0) + 1
            continue
        if item_type.classification == PayItemClassification.DEDUCTION:
            if (
                assignment.tracking_mode == 'declining'
                and assignment.remaining_balance is not None
                and assignment.remaining_balance <= 0
            ):
                continue
            _flag(employee, 'active deductions')
        else:
            _flag(employee, 'other pay items')
    for employee_id, counts in mirrored_counts.items():
        for key, count in counts.items():
            if count > 1:
                _flag(by_pk[employee_id], f'multiple active {key.replace("_", " ")} assignments')

    for employee in eligible:
        if employee.employee_type == 'daily':
            _flag(employee, 'daily-worker attendance')

    leave_reasons = approved_leave_reasons(company_id, [employee.employee_id for employee in eligible], payroll_date)
    for code, facts in leave_reasons.items():
        employee = next((row for row in eligible if row.employee_id == code), None)
        if employee is not None:
            for fact in facts:
                _flag(employee, fact)

    # Facts the monthly worksheet owns for this month: a saved bonus, saved
    # absence days, or overtime entries. Zero values never refuse.
    for code, facts in worksheet_fact_reasons(
        company_id, [employee.employee_id for employee in eligible], payroll_date
    ).items():
        employee = next((row for row in eligible if row.employee_id == code), None)
        if employee is not None:
            for fact in facts:
                _flag(employee, fact)

    for record in EmployeeAllowance.query.filter(
        EmployeeAllowance.company_id == company_id,
        EmployeeAllowance.employee_id.in_(employee_ids),
        EmployeeAllowance.is_active.is_(True),
        or_(EmployeeAllowance.effective_date.is_(None), EmployeeAllowance.effective_date <= period_end),
        or_(EmployeeAllowance.end_date.is_(None), EmployeeAllowance.end_date >= period_end),
    ).all():
        employee = by_pk.get(record.employee_id)
        if employee is not None:
            _flag(employee, 'itemised allowance records')

    if unsupported:
        code = min(unsupported)
        facts = ' and '.join(sorted(unsupported[code]))
        return jsonify(
            {
                'ok': False,
                'error': (
                    f'Use Last Payroll cannot include {facts} for {code}. '
                    'Use the monthly worksheet review instead; no payroll preview was created.'
                ),
                'unsupported_employees': sorted(unsupported),
                'excluded_employees': excluded_employees,
            }
        ), 400

    # Preview rows from current employee facts. The undifferentiated
    # allowance is stamped the same way the CSV upload path does, so
    # approval mirrors it into a General Allowance assignment.
    preview_employees = []
    full_rows = []
    total_gross = total_tax = total_pension = total_net = Decimal('0')
    for employee in eligible:
        basic = float(employee.basic_salary or 0)
        allowances = float(employee.allowances or 0)
        result = calculate_payroll(basic, allowances)
        total_gross += result['gross']
        total_tax += result['tax']
        total_pension += result['pension_employee']
        total_net += result['net']
        is_new = employee.employee_id not in prior_codes
        bank_account = employee.bank_account or employee.bank_or_telebirr or ''
        preview_employees.append(
            {
                'id': employee.employee_id,
                'name': employee.name or '',
                'tin': employee.tin or '',
                'basic': basic,
                'allowances': allowances,
                'gross': result['gross'],
                'tax': result['tax'],
                'pension': result['pension_employee'],
                'net': result['net'],
                'bank_account': bank_account,
                'department': employee.department or '',
                'is_new': is_new,
            }
        )
        # Full-shape row (the keys the CSV upload path produces) so that
        # validation -> draft -> approval works without client round-trips.
        # The explicit last_run_review marker identifies these rows at
        # validate and approval: the reviewed figures must be re-verified
        # when the draft is approved, and worksheet-fact refusals apply.
        full_rows.append(
            {
                'id': employee.employee_id,
                'name': employee.name or '',
                'tin': employee.tin or '',
                'fayda_fin': employee.fayda_fin or '',
                'basic': basic,
                'allowances': allowances,
                'bank_account': bank_account,
                'bank': bank_account,
                '_bank_file_supplied': False,
                'department': employee.department or '',
                'position': employee.position or '',
                'start_date': employee.start_date.isoformat() if employee.start_date else None,
                'is_new': is_new,
                'last_run_review': True,
                'gross': float(result['gross']),
                'tax': float(result['tax']),
                'pension_employee': float(result['pension_employee']),
                'pension_employer': float(result['pension_employer']),
                'net': float(result['net']),
            }
        )
    _annotate_general_allowance(company_id, full_rows)

    # Store server-side and issue a single-use token (same flow as file upload)
    now = datetime.now(UTC).replace(tzinfo=None)
    token = uuid.uuid4().hex
    PayrollPreview.query.filter_by(user_id=current_user.id, company_id=company_id).delete()
    db.session.add(
        PayrollPreview(
            token=token,
            company_id=company_id,
            user_id=current_user.id,
            employee_data=full_rows,
            filename=f'Last Payroll ({last_run.reference})',
            created_at=now,
            expires_at=now + timedelta(hours=1),
        )
    )
    db.session.commit()

    return jsonify(
        {
            'ok': True,
            'run_reference': last_run.reference,
            'run_date': str(last_run.run_date),
            'period': last_run.period or '',
            'employee_count': len(preview_employees),
            'new_employee_count': sum(1 for row in preview_employees if row['is_new']),
            'employees': preview_employees,
            'excluded_employees': excluded_employees,
            'totals': {
                'gross': total_gross,
                'tax': total_tax,
                'pension': total_pension,
                'net': total_net,
            },
            'preview_token': token,
        }
    )


@payroll_bp.route('/payroll/api/preview', methods=['POST'])
@login_required
@role_required('owner', 'accountant')
def api_preview():
    """Parse uploaded CSV/Excel and return employee data as JSON.
    Does NOT create a payroll run — just shows a preview."""
    if 'file' not in request.files:
        return jsonify({'ok': False, 'error': 'No file uploaded.'}), 400

    file = request.files['file']
    if file.filename == '':
        return jsonify({'ok': False, 'error': 'No file selected.'}), 400

    ext = file.filename.rsplit('.', 1)[-1].lower() if '.' in file.filename else ''
    if ext not in ('csv', 'xlsx', 'xls'):
        return jsonify({'ok': False, 'error': 'Only CSV and Excel files are accepted.'}), 400

    # Save temp file
    filename = secure_filename(file.filename)
    filename = f'{uuid.uuid4().hex[:8]}_{filename}'
    filepath = os.path.join(current_app.config['UPLOAD_FOLDER'], filename)
    file.save(filepath)

    try:
        parse_warnings = []
        employees_data, row_errors = parse_and_calculate_payroll(
            filepath, company_id=_company_id(), warnings=parse_warnings
        )

        if row_errors:
            return jsonify(
                {
                    'ok': False,
                    'error': 'Correct all row errors before previewing payroll. ' + row_errors[0],
                    'row_errors': row_errors[:10],
                    'warnings': parse_warnings[:10],
                }
            ), 400

        limit_msg = check_csv_row_limit(employees_data)
        if limit_msg:
            return jsonify({'ok': False, 'error': limit_msg}), 400

        if not employees_data:
            return jsonify({'ok': False, 'error': 'No valid data rows found in file.'}), 400

        from payroll_engine.services.start_date_eligibility import no_eligible_message, partition_rows

        employees_data, excluded_employees = partition_rows(employees_data, _company_id(), month_end(date.today()))
        if not employees_data:
            return jsonify(
                {
                    'ok': False,
                    'error': no_eligible_message(excluded_employees),
                    'excluded_employees': excluded_employees,
                }
            ), 400

        unsupported_reason = csv_review_unsupported_reason(_company_id(), employees_data)
        if unsupported_reason:
            return jsonify({'ok': False, 'error': unsupported_reason}), 400

        # Build preview (strip heavy fields)
        preview = []
        for e in employees_data:
            preview.append(
                {
                    'id': e['id'],
                    'name': e['name'],
                    'tin': e.get('tin', ''),
                    'basic': e['basic'],
                    'allowances': e['allowances'],
                    'gross': e['gross'],
                    'tax': e['tax'],
                    'pension': e['pension_employee'],
                    'net': e['net'],
                    'bank_account': e.get('bank', ''),
                    'department': e.get('department', ''),
                }
            )

        total_gross = sum(e['gross'] for e in employees_data)
        total_tax = sum(e['tax'] for e in employees_data)
        total_pension = sum(e['pension_employee'] for e in employees_data)
        total_net = sum(e['net'] for e in employees_data)

        # Store full payroll data SERVER-SIDE. Sensitive fields (salaries,
        # TIN, bank accounts) must never live in cookies or client round-trips;
        # the client only receives an opaque single-use token.
        now = datetime.now(UTC).replace(tzinfo=None)
        token = uuid.uuid4().hex

        # One active preview per user — drop stale ones
        PayrollPreview.query.filter_by(user_id=current_user.id, company_id=_company_id()).delete()

        db.session.add(
            PayrollPreview(
                token=token,
                company_id=_company_id(),
                user_id=current_user.id,
                employee_data=employees_data,
                filename=file.filename,
                created_at=now,
                expires_at=now + timedelta(hours=1),
            )
        )
        db.session.commit()

        return jsonify(
            {
                'ok': True,
                'filename': file.filename,
                'employee_count': len(preview),
                'employees': preview,
                'excluded_employees': excluded_employees,
                'warnings': parse_warnings[:10],
                'row_errors': row_errors[:10],
                'totals': {
                    'gross': total_gross,
                    'tax': total_tax,
                    'pension': total_pension,
                    'net': total_net,
                },
                'preview_token': token,
            }
        )
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 400
    finally:
        # Clean up temp file
        with contextlib.suppress(OSError):
            os.remove(filepath)


@payroll_bp.route('/payroll/api/validate', methods=['POST'])
@login_required
@role_required('owner', 'accountant')
def api_validate():
    """Run validation on previewed data and return results as JSON.
    Also creates the draft payroll run so confirm step can use it.

    The full payroll payload is loaded SERVER-SIDE via the single-use
    preview token issued by /api/preview — never accepted from the client.
    """
    token = request.form.get('preview_token') or (request.get_json(silent=True) or {}).get('preview_token')
    if not token:
        return jsonify({'ok': False, 'error': 'No preview data. Upload a file first.'}), 400

    preview = PayrollPreview.query.filter_by(token=token, company_id=_company_id()).first()
    if not preview or preview.company_id != _company_id() or preview.user_id != current_user.id:
        return jsonify({'ok': False, 'error': 'Invalid preview. Upload a file again.'}), 400
    if preview.expires_at < datetime.now(UTC).replace(tzinfo=None):
        db.session.delete(preview)
        db.session.commit()
        return jsonify({'ok': False, 'error': 'Preview expired. Upload a file again.'}), 400

    from payroll_engine.services.start_date_eligibility import no_eligible_message, partition_rows

    employees_data, newly_excluded = partition_rows(preview.employee_data, _company_id(), month_end(date.today()))
    if not employees_data:
        db.session.delete(preview)
        db.session.commit()
        return jsonify(
            {
                'ok': False,
                'error': no_eligible_message(newly_excluded),
                'excluded_employees': newly_excluded,
            }
        ), 400

    unsupported_reason = csv_review_unsupported_reason(_company_id(), employees_data)
    if unsupported_reason:
        db.session.delete(preview)
        db.session.commit()
        return jsonify({'ok': False, 'error': unsupported_reason}), 400

    # Issue #202: a Use Last Payroll review cannot include worksheet facts for
    # the pay month (saved bonus, saved absence days, overtime entries). Check
    # again at validate in case one was saved after the preview was issued.
    if any(isinstance(row, dict) and row.get('last_run_review') for row in employees_data):
        fact_reasons = worksheet_fact_reasons(_company_id(), [row.get('id') for row in employees_data], date.today())
        if fact_reasons:
            code = min(fact_reasons)
            facts = ' and '.join(sorted(fact_reasons[code]))
            db.session.delete(preview)
            db.session.commit()
            return jsonify(
                {
                    'ok': False,
                    'error': (
                        f'Use Last Payroll cannot include {facts} for {code}. '
                        'Use the monthly worksheet review instead; no payroll draft was created.'
                    ),
                }
            ), 400

    previous_payslips = get_previous_payslips(_company_id())
    validation_results = validate_payroll_data(
        employees_data,
        company_id=_company_id(),
        previous_payslips=previous_payslips,
        payroll_date=date.today(),
    )
    summary = get_summary(validation_results)

    # Check duplicate period
    period_str = build_period_string()
    dup = check_duplicate_period(_company_id(), period_str)
    if dup:
        return jsonify({'ok': False, 'error': dup[0]}), 409

    # Create the actual payroll run (draft)
    try:
        result = create_payroll_run(
            company_id=_company_id(),
            employees_data=employees_data,
            validation_results=validation_results,
        )
    except ValueError as error:
        db.session.rollback()
        return jsonify({'ok': False, 'error': str(error)}), 400

    # Consume the preview — single use
    db.session.delete(preview)
    db.session.commit()

    # Serialize validation results
    vr_list = []
    for vr in validation_results:
        vr_list.append(
            {
                'rule_code': vr.rule_code,
                'severity': vr.severity,
                'message': vr.message,
                'hint': getattr(vr, 'hint', ''),
                'employee_name': getattr(vr, 'employee_name', ''),
                'employee_id': getattr(vr, 'employee_id', ''),
            }
        )

    total_gross = sum(e['gross'] for e in employees_data)
    total_tax = sum(e['tax'] for e in employees_data)
    total_net = sum(e['net'] for e in employees_data)

    return jsonify(
        {
            'ok': True,
            'run_id': result['run_id'],
            'summary': {
                'total': summary.get('total', len(vr_list)),
                'blocks': summary.get('blocks', 0),
                'flags': summary.get('flags', 0),
                'warns': summary.get('warns', 0),
                'can_proceed': summary.get('can_proceed', True),
                'requires_approval': summary.get('requires_approval', False),
            },
            'validation': vr_list,
            'excluded_employees': newly_excluded,
            'totals': {
                'gross': total_gross,
                'tax': total_tax,
                'net': total_net,
                'employees': len(employees_data),
            },
        }
    )


# Inline PDF generation caps — when RQ/Redis is unavailable, these cap the number
# of PDFs generated synchronously to prevent HTTP timeouts.
# batch_payslips route blocks above this cap (user must download individually or add Redis).
INLINE_PDF_CAP_BATCH = 50  # ~1.4s at 28ms/PDF — safe for gunicorn 120s timeout
# download_all route warns above this cap but still proceeds.
INLINE_PDF_CAP_DOWNLOAD = 100  # ~2.8s at 28ms/PDF — still within timeout


@payroll_bp.before_request
@login_required
def payroll_require_login():
    """All payroll routes require login."""
    pass


@payroll_bp.after_request
def add_cache_headers(response):
    """Add Cache-Control headers to payroll responses.

    - JSON API endpoints (dashboard, cockpit): private, max-age=300
    - Mutations (POST): no-store
    - HTML pages: no-cache (always fresh for user-facing pages)
    """
    if request.method == 'POST':
        response.headers['Cache-Control'] = 'no-store'
        return response

    # JSON API endpoints — cache for 5 minutes
    if response.content_type and 'application/json' in response.content_type:
        response.headers['Cache-Control'] = 'private, max-age=300'
    else:
        # HTML pages — no-cache (user should always see fresh data)
        response.headers['Cache-Control'] = 'no-cache'

    return response


@payroll_bp.route('/payroll/template')
@login_required
@role_required('owner', 'accountant')
def download_csv_template():
    """Download a CSV template with example data."""
    import csv
    import io

    from flask import Response

    output = io.StringIO()
    output.write('\ufeff')  # UTF-8 BOM for Excel compatibility
    writer = csv.writer(output)

    # Comment rows (ignored by most CSV parsers)
    writer.writerow(['# bank_account format: bank_name:account_number'])
    writer.writerow(['# supported banks: cbe, dashen, awash, telebirr'])
    writer.writerow([])

    # Headers
    writer.writerow(
        ['employee_id', 'name', 'tin', 'basic_salary', 'allowances', 'bank_account', 'department', 'position']
    )

    # Example data — values are plain but the function is wired for future use
    writer.writerow(
        [
            prevent_csv_injection('EMP001'),
            prevent_csv_injection('Dawit Mekonnen'),
            prevent_csv_injection('1234567890'),
            '10000',
            '2000',
            prevent_csv_injection('cbe:1000123456789'),
            prevent_csv_injection('Sales'),
            prevent_csv_injection('Sales Manager'),
        ]
    )
    writer.writerow(
        [
            prevent_csv_injection('EMP002'),
            prevent_csv_injection('Hana Tesfaye'),
            prevent_csv_injection('0987654321'),
            '5000',
            '500',
            prevent_csv_injection('dashen:2000987654321'),
            prevent_csv_injection('Factory'),
            prevent_csv_injection('Worker'),
        ]
    )
    writer.writerow(
        [
            prevent_csv_injection('EMP003'),
            prevent_csv_injection('Kebede Alemu'),
            prevent_csv_injection('1122334455'),
            '15000',
            '3000',
            prevent_csv_injection('awash:3000112233445'),
            prevent_csv_injection('Finance'),
            prevent_csv_injection('Accountant'),
        ]
    )

    csv_content = output.getvalue()
    return Response(
        csv_content,
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': 'attachment; filename=payroll_template.csv'},
    )


@payroll_bp.route('/payroll/prefilled-csv')
@login_required
@role_required('owner', 'accountant')
def download_prefilled_csv():
    """Download CSV pre-filled with current employee data."""
    import csv
    import io

    from flask import Response

    employees = Employee.query.filter_by(company_id=_company_id(), is_deleted=False).order_by(Employee.name).all()

    output = io.StringIO()
    output.write('\ufeff')  # UTF-8 BOM
    writer = csv.writer(output)
    writer.writerow(['# Pre-filled with your current employees. Update salaries and upload.'])
    writer.writerow(['# bank_account format: bank_name:account_number'])
    writer.writerow([])
    writer.writerow(
        ['employee_id', 'name', 'tin', 'basic_salary', 'allowances', 'bank_account', 'department', 'position']
    )

    for emp in employees:
        writer.writerow(
            [
                prevent_csv_injection(emp.employee_id or ''),
                prevent_csv_injection(emp.name or ''),
                prevent_csv_injection(emp.tin or ''),
                str(emp.basic_salary or 0),
                str(emp.allowances or 0),
                prevent_csv_injection(emp.bank_account or emp.bank_or_telebirr or ''),
                prevent_csv_injection(emp.department or ''),
                prevent_csv_injection(emp.position or ''),
            ]
        )

    if not employees:
        writer.writerow(['EMP001', 'Example Employee', '1234567890', '5000', '0', '', '', ''])

    csv_content = output.getvalue()
    return Response(
        csv_content,
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': 'attachment; filename=payroll_prefilled.csv'},
    )


@payroll_bp.route('/payroll/cockpit')
@login_required
def cockpit():
    """Accountant Cockpit — landing page.

    Answers 5 questions in 10 seconds:
    1. What needs my attention?
    2. What changed since last payroll?
    3. Is anything unusual?
    4. Am I ready to file?
    5. What is blocking me?
    """
    import logging

    logger = logging.getLogger('payroll_engine')

    cid = _company_id()
    from payroll_engine import models as cockpit_models

    try:
        data = build_cockpit(cid, db, cockpit_models)
    except Exception:
        logger.exception('Error building cockpit for company %d', cid)
        flash('Unable to load cockpit data. Some sections may be unavailable.', 'warning')
        data = None

    if not data:
        flash('Unable to load cockpit data.', 'danger')
        return redirect(url_for('payroll.payroll_upload'))

    return render_template('cockpit.html', cockpit=data, year=date.today().year)


@payroll_bp.route('/payroll/dashboard')
@login_required
def role_dashboard():
    """Role-based dashboard — shows different views based on user role.

    Owner:    Business view — costs, compliance, filing
    Accountant: Payroll view — calculations, tax, filing, exceptions
    HR:       People view — headcount, leave, employee data
    Employee: Self-service — payslip, leave, profile
    """
    cid = _company_id()
    from payroll_engine import models as dash_models

    data = build_role_cockpit(current_user, cid, db, dash_models)

    if not data:
        flash('Unable to load dashboard.', 'danger')
        return redirect(url_for('payroll.payroll_upload'))

    return render_template(
        'role_dashboard.html', dashboard=data, company=db.session.get(Company, cid), year=date.today().year
    )


@payroll_bp.route('/payroll/api/dashboard')
@login_required
@limiter.limit('60 per minute')
def api_dashboard():
    """Dashboard API — JSON with metrics, trends, widgets.

    Used by role dashboard for dynamic updates and drill-down.
    """
    cid = _company_id()
    from payroll_engine import models as dash_models

    data = get_dashboard_data(current_user, cid, db, dash_models)
    return jsonify(data)


@payroll_bp.route('/payroll/api/cockpit')
@login_required
@limiter.limit('60 per minute')
def api_cockpit():
    """Cockpit API — returns JSON for dynamic updates.

    Used by the cockpit page for polling and inline actions.
    """
    import logging

    logger = logging.getLogger('payroll_engine')

    cid = _company_id()
    from payroll_engine import models as cockpit_models

    try:
        data = build_cockpit(cid, db, cockpit_models)
    except Exception as e:
        logger.exception('Error building cockpit API for company %d', cid)
        return jsonify({'error': 'Unable to load cockpit data', 'details': str(e)}), 500

    if not data:
        return jsonify({'error': 'Unable to load cockpit data'}), 500

    def serialize_attention(item):
        return {
            'priority': item.priority,
            'title': item.title,
            'description': item.description,
            'action_url': item.action_url,
            'action_label': item.action_label,
        }

    return jsonify(
        {
            'company_name': data.company_name,
            'period': data.period,
            'last_updated': data.last_updated,
            'status': data.status,
            'status_message': data.status_message,
            'attention_items': [serialize_attention(i) for i in data.attention_items],
            'narrative': data.narrative,
            'change_summary_available': data.change_summary_available,
            'employee_count': data.employee_count,
            'headcount_change': data.headcount_change,
            'gross_delta_pct': data.gross_delta_pct,
            'has_unusual': data.has_unusual,
            'unusual_items': [serialize_attention(i) for i in data.unusual_items],
            'filing_steps': [
                {
                    'name': s.name,
                    'name_am': s.name_am,
                    'status': s.status,
                    'deadline': s.deadline,
                    'days_remaining': s.days_remaining,
                    'action_url': s.action_url,
                    'action_label': s.action_label,
                }
                for s in data.filing_steps
            ],
            'filing_ready': data.filing_ready,
            'filing_all_done': data.filing_all_done,
            'has_blocking': data.has_blocking,
            'blocking_items': [serialize_attention(i) for i in data.blocking_items],
            'component_errors': data.component_errors,
        }
    )


@payroll_bp.route('/payroll/api/cockpit/dismiss', methods=['POST'])
@login_required
def api_cockpit_dismiss():
    """Dismiss an attention item.

    Stores dismissed items so they don't reappear.
    """
    data = request.get_json()
    item_key = data.get('key') if data else None
    if not item_key:
        return jsonify({'error': 'Missing item key'}), 400

    # Store in session for now (persistent storage would use a DB table)
    dismissed = session.get('cockpit_dismissed', [])
    if item_key not in dismissed:
        dismissed.append(item_key)
        session['cockpit_dismissed'] = dismissed

    return jsonify({'dismissed': item_key})


def _annotate_general_allowance(company_id, employees_data):
    """Mark each CSV row's undifferentiated `allowances` for assignment creation.

    The legacy CSV has a single `allowances` column with no item breakdown. The
    engine assembles gross from assignments, so that bare number would vanish.
    We stamp it onto the draft row under 'general_allowance'; process_payroll
    then creates one PayrollItemAssignment per employee against the company's
    General Allowance item, which is created from the catalog on demand.

    Returns the number of rows annotated. Pure in-memory: nothing is written
    here, so a rejected upload leaves no trace.
    """
    from payroll_engine.catalog import seed_company_catalog
    from payroll_engine.constants import COMPANY_TEMPLATE_ITEM_KEYS
    from payroll_engine.models_payroll_elements import PayItemType

    target_key = COMPANY_TEMPLATE_ITEM_KEYS.GENERAL_ALLOWANCE.value
    count = 0
    for row in employees_data:
        amount = row.get('allowances') or 0
        try:
            amount = float(amount)
        except (TypeError, ValueError):
            amount = 0.0
        if amount > 0:
            row['general_allowance'] = amount
            count += 1
        else:
            row['general_allowance'] = None

    if count:
        # Make sure the company has the item before any row is processed.
        existing = PayItemType.query.filter_by(company_id=company_id, key=target_key).first()
        if existing is None:
            seed_company_catalog(company_id)
    return count


@payroll_bp.route('/payroll', methods=['GET', 'POST'])
@login_required
@role_required('owner', 'accountant')
def payroll_upload():
    """
    Upload CSV for payroll processing.
    Creates a DRAFT payroll run and runs validation before any money moves.
    """
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file selected.', 'danger')
            return redirect(request.url)

        file = request.files['file']
        if file.filename == '':
            flash('No file selected.', 'danger')
            return redirect(request.url)

        if not (
            file.filename.lower().endswith('.csv')
            or file.filename.lower().endswith('.xlsx')
            or file.filename.lower().endswith('.xls')
        ):
            flash('Only CSV and Excel files are allowed.', 'danger')
            return redirect(request.url)

        is_excel = file.filename.lower().endswith(('.xlsx', '.xls'))

        # MIME sniffing — reject non-CSV/non-Excel content
        mime_header = file.read(512)
        file.seek(0)
        if not is_excel and mime_header and mime_header[:1] not in (b'\xef', b'#', b'"', b'\r', b'\n', b' '):
            decoded = mime_header.decode('utf-8', errors='replace')
            first_non_space = decoded.lstrip()[:1]
            if first_non_space and not (first_non_space.isalpha() or first_non_space in (',', '"', '#', '\ufeff')):
                flash('File does not appear to be a valid CSV.', 'danger')
                return redirect(request.url)

        # Save file
        filename = secure_filename(file.filename)
        filename = f'{uuid.uuid4().hex[:8]}_{filename}'
        filepath = os.path.join(current_app.config['UPLOAD_FOLDER'], filename)
        file.save(filepath)

        try:
            parse_warnings = []
            employees_data, row_errors = parse_and_calculate_payroll(
                filepath, company_id=_company_id(), warnings=parse_warnings
            )

            limit_msg = check_csv_row_limit(employees_data)
            if limit_msg:
                flash(limit_msg, 'danger')
                return redirect(request.url)

            if row_errors:
                for err in row_errors[:5]:
                    flash(err, 'danger')
                if len(row_errors) > 5:
                    flash(f'... and {len(row_errors) - 5} more row error(s).', 'danger')
                flash('Correct the row errors before creating payroll.', 'danger')
                return redirect(request.url)

            if not employees_data:
                raise ValueError('No valid data rows in CSV')

            from payroll_engine.services.start_date_eligibility import no_eligible_message, partition_rows

            employees_data, excluded_employees = partition_rows(employees_data, _company_id(), month_end(date.today()))
            if not employees_data:
                flash(no_eligible_message(excluded_employees), 'danger')
                return redirect(request.url)

            unsupported_reason = csv_review_unsupported_reason(_company_id(), employees_data)
            if unsupported_reason:
                flash(unsupported_reason, 'danger')
                return redirect(request.url)

            # Legacy CSV format is (basic_salary, allowances) -- one
            # undifferentiated allowance column. Under the elements model that
            # number has to live on an assignment, so record it on the draft row
            # and let process_payroll materialise a General Allowance
            # assignment. No itemised CSV columns in this phase.
            _annotate_general_allowance(_company_id(), employees_data)

            previous_payslips = get_previous_payslips(_company_id())

            validation_results = validate_payroll_data(
                employees_data,
                company_id=_company_id(),
                previous_payslips=previous_payslips,
                payroll_date=date.today(),
            )
            summary = get_summary(validation_results)

            period_str = build_period_string()
            dup = check_duplicate_period(
                _company_id(),
                period_str,
            )
            if dup:
                flash(dup[0], 'danger')
                return redirect(url_for('payroll.payroll_runs'))

            result = create_payroll_run(
                company_id=_company_id(),
                employees_data=employees_data,
                validation_results=validation_results,
            )

            return render_template(
                'validation_results.html',
                run_id=result['run_id'],
                results=result['validation_results'],
                summary=summary,
                employees=result['employees_data'],
                excluded_employees=excluded_employees + result.get('excluded_employees', []),
                parse_warnings=parse_warnings,
                total_gross=result['total_gross'],
                total_tax=result['total_tax'],
                total_net=result['total_net'],
                year=date.today().year,
            )

        except (UnrecognisedPayrollColumnError, ConflictingEmployeeIdColumnsError) as e:
            flash(str(e), 'danger')
            return redirect(request.url)
        except ValueError as e:
            from payroll_engine.rule_errors import MissingPayrollRuleError, PayrollRuleLookupError

            if isinstance(e, (MissingPayrollRuleError, PayrollRuleLookupError)):
                db.session.rollback()
                flash(str(e), 'danger')
                return redirect(request.url)
            log_and_flash_error(
                'Could not process the payroll file. Please check the CSV and try again.',
                e,
            )
            return redirect(request.url)
        except Exception as e:
            log_and_flash_error('Could not process the payroll file. Please check the CSV and try again.', e)
            return redirect(request.url)

    has_completed_run = PayrollRun.query.filter_by(company_id=_company_id(), status='completed').first() is not None
    return render_template('payroll_upload.html', year=date.today().year, has_completed_run=has_completed_run)


@payroll_bp.route('/payroll/<int:run_id>/confirm')
@login_required
@role_required('owner', 'accountant')
def payroll_confirm(run_id):
    """Show confirmation page before approval. Password re-auth required."""
    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()
    if run.status not in ('review', 'pending_approval'):
        if run.status in ('completed', 'locked'):
            # No-JS fallback (issue #161): an approved run must never show the
            # approval form again, and the outcome must be visible without JS.
            return render_template('payroll_already_approved.html', run=run)
        if run.status == 'rejected':
            # A blocked run cannot be approved as-is; show the outcome without
            # an approve form. Leave rejections point to the monthly worksheet;
            # eligibility rejections keep the #194 upload wording.
            leave_rejection = None
            from payroll_engine.models import AuditLog

            for entry in (
                AuditLog.query.filter_by(company_id=_company_id(), action='payroll_rejected')
                .order_by(AuditLog.id.desc())
                .limit(20)
                .all()
            ):
                details = entry.details or {}
                if details.get('run_id') == run.id and details.get('reason') in (
                    'approved_leave_after_upload',
                    'worksheet_facts_after_review',
                ):
                    leave_rejection = details
                    break
            return render_template('payroll_rejected.html', run=run, leave_rejection=leave_rejection)
        flash('This payroll run is not in review status.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))
    identity_scope = f'{_company_id()}:{current_user.id}:{run.id}:{run.version_id}'
    keys = dict(session.get('approval_form_keys', {}))
    if identity_scope not in keys:
        run_scope = f'{_company_id()}:{current_user.id}:{run.id}:'
        keys = {scope: key for scope, key in keys.items() if not scope.startswith(run_scope)}
        # Keep the signed session cookie bounded when the owner reviews many runs.
        keys = dict(list(keys.items())[-15:])
        keys[identity_scope] = str(uuid.uuid4())
        session['approval_form_keys'] = keys
    draft = PayrollDraft.query.filter_by(company_id=_company_id(), payroll_run_id=run.id).first()
    employees_data = draft.employee_data if draft else []
    if run.source == 'spreadsheet':
        from payroll_engine.services.worksheet_review import display_rows

        employees_data = display_rows(employees_data)
    from payroll_engine.services.tin_compliance import missing_tin_employees, missing_tin_fingerprint

    missing_tin = missing_tin_employees(employees_data)
    total_gross = sum(e.get('gross', 0) for e in employees_data)
    total_tax = sum(e.get('tax', 0) for e in employees_data)
    total_pension = sum(e.get('pension_employee', 0) for e in employees_data)
    total_net = sum(e.get('net', 0) for e in employees_data)
    # Employer cost (issue #81): gross plus every employer-side charge the
    # engine evaluated for the row. Rows carrying no employer-charge detail
    # (older itemised drafts) report None, so the screen shows a total only
    # when every employee's figure can be substantiated from stored facts.
    from payroll_engine.services.worksheet_review import employer_cost_of

    employer_costs = [employer_cost_of(e) for e in employees_data]
    total_employer_cost = (
        round(sum(employer_costs), 2) if employees_data and all(cost is not None for cost in employer_costs) else None
    )
    for employee_row, cost in zip(employees_data, employer_costs, strict=True):
        employee_row['employer_cost'] = cost
    blocks = (
        PayrollValidationResult.query.filter_by(payroll_run_id=run.id, severity='BLOCK')
        .filter(PayrollValidationResult.overridden.is_(False) | PayrollValidationResult.overridden.is_(None))
        .all()
    )
    flags = PayrollValidationResult.query.filter_by(payroll_run_id=run.id, severity='FLAG').all()
    # Add tax breakdown and calculation flow for each employee
    from payroll_engine.payroll import generate_calculation_flow
    from payroll_engine.rule_errors import MissingPayrollRuleError, PayrollRuleLookupError
    from payroll_engine.tax import calculate_tax_breakdown

    try:
        for emp in employees_data:
            taxable = emp.get('taxable', emp.get('gross', 0) - emp.get('pension_employee', 0))
            calculation_date = emp.get('calculation_date') or run.run_date.isoformat()
            emp['tax_breakdown'] = calculate_tax_breakdown(taxable, calculation_date)
            emp['calc_flow'] = generate_calculation_flow(dict(emp, calculation_date=calculation_date))
    except (MissingPayrollRuleError, PayrollRuleLookupError) as error:
        db.session.rollback()
        flash(str(error), 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run_id))

    return render_template(
        'payroll_confirm.html',
        salary_reasons=SALARY_REASONS,
        run=run,
        employees=employees_data,
        employee_count=len(employees_data),
        total_gross=round(total_gross, 2),
        total_tax=round(total_tax, 2),
        total_pension=round(total_pension, 2),
        total_net=round(total_net, 2),
        total_employer_cost=total_employer_cost,
        blocks=blocks,
        flags=flags,
        approval_idempotency_key=keys[identity_scope],
        missing_tin_employees=missing_tin,
        missing_tin_fingerprint=missing_tin_fingerprint(missing_tin),
    )


@payroll_bp.route('/payroll/<int:run_id>/reject', methods=['POST'])
@login_required
@role_required('owner', 'accountant')
def reject_payroll(run_id):
    """Reject a payroll run and send back to draft with reason."""
    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()
    if run.status != 'review':
        flash('Can only reject payroll in review status.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))
    reason = request.form.get('reason', '').strip()
    if not reason:
        flash('Please provide a reason for rejection.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))
    run.status = 'draft'
    # Store rejection reason in audit log
    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='payroll_rejected',
        details={'run_id': run.id, 'reason': reason},
    )
    db.session.commit()
    flash(f'Payroll rejected: {reason}', 'warning')
    return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))


@payroll_bp.route('/payroll/approve', methods=['POST'])
@login_required
@role_required('owner')
@limiter.limit('10 per minute')
def approve_payroll():
    """
    Approve a payroll run and process it.
    This is the final step — money moves, payslips are generated.

    Timing logs (issue #161): each step logs duration with run_id for Render log correlation.
    The browser submits with `X-Approval-Outcome: json` so an explicit pre-commit
    failure is distinguishable from a lost response. Absence of a response is
    never reported as "not approved"; the page keeps checking the run status.
    """
    import time

    from payroll_engine.services.payroll_service import (
        apply_flag_overrides,
        missing_saved_bank_message,
        process_payroll,
    )

    logger = logging.getLogger('payroll_engine')
    wants_json = request.headers.get('X-Approval-Outcome') == 'json'

    def _fail(message, status_code=409, endpoint='payroll.payroll_confirm', extra=None, **values):
        if wants_json:
            payload = {'ok': False, 'outcome': 'failed', 'message': message}
            if extra:
                payload.update(extra)
            return jsonify(payload), status_code
        flash(message, 'danger')
        return redirect(url_for(endpoint, **values))

    def _approved(run, message=None, replay=False):
        if wants_json:
            payload = {
                'ok': True,
                'outcome': 'approved',
                'run_id': run.id,
                'redirect_url': url_for('payroll.payroll_run_detail', run_id=run.id),
            }
            if message:
                payload['message'] = message
            if replay:
                payload['replay'] = True
            return jsonify(payload)
        if message:
            flash(message, 'success')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    run_id = request.form.get('run_id')
    password = request.form.get('password', '')
    if not run_id:
        return _fail('Invalid request.', 400, 'payroll.payroll_runs')

    try:
        run_id_int = int(run_id)
    except (TypeError, ValueError):
        return _fail('Invalid request.', 400, 'payroll.payroll_runs')

    step_start = time.perf_counter()

    def _log_step(step_name, start_time):
        elapsed = time.perf_counter() - start_time
        logger.info(f'approval_step run_id={run_id_int} step={step_name} duration_ms={elapsed * 1000:.0f}')

    # Password re-authentication
    if not password or not current_user.check_password(password):
        return _fail(
            'Incorrect password. Approval cancelled.',
            401,
            'payroll.payroll_confirm',
            run_id=run_id_int,
        )
    _log_step('password_check', step_start)
    step_start = time.perf_counter()

    # MFA verification (if enabled)
    if current_user.mfa_enabled:
        totp_code = request.form.get('totp_code', '').strip()
        if not totp_code or not current_user.verify_totp(totp_code):
            return _fail(
                'Invalid MFA code. Approval cancelled.',
                401,
                'payroll.payroll_confirm',
                run_id=run_id_int,
            )
    _log_step('mfa_check', step_start)
    step_start = time.perf_counter()

    from payroll_engine.approval_idempotency import approval_identity, approval_replay, claim_approval, find_approval

    try:
        identity = approval_identity()
    except ValueError:
        return jsonify({'ok': False, 'error': 'Idempotency key is too long'}), 400
    record = find_approval(identity, _company_id())
    if record is not None:
        return approval_replay(record, identity, current_user.id, as_json=wants_json)
    _log_step('idempotency_check', step_start)
    step_start = time.perf_counter()

    # SELECT ... FOR UPDATE — prevents double-approval on concurrent requests
    run = PayrollRun.query.filter_by(id=run_id_int, company_id=_company_id()).with_for_update().first_or_404()

    # A concurrent request may have committed while we waited for this run.
    record = find_approval(identity, _company_id())
    if record is not None:
        return approval_replay(record, identity, current_user.id, as_json=wants_json)
    _log_step('row_lock', step_start)
    step_start = time.perf_counter()

    if run.status not in ('review', 'pending_approval'):
        if run.status in ('completed', 'locked'):
            return _approved(
                run, message='This payroll was already approved. Review the approved results below.', replay=True
            )
        return _fail(
            'This payroll run is not ready for approval.',
            409,
            'payroll.payroll_run_detail',
            run_id=run.id,
        )

    submitted_version = request.form.get('run_version')
    if submitted_version is not None and submitted_version != str(run.version_id):
        return _fail(
            'Payroll review changed. Review the current amounts before approving.',
            409,
            'payroll.payroll_confirm',
            run_id=run.id,
        )

    # Issue #201: a leave approved after upload cannot be represented in the
    # uploaded figures. Refuse approval, reject the run so it does not block
    # the monthly worksheet, and point the user there.
    from payroll_engine.services.payroll_service import refuse_upload_run_for_late_leave

    late_leave_message = refuse_upload_run_for_late_leave(
        run, _company_id(), current_user.id, current_user.email, request.remote_addr
    )
    if late_leave_message:
        return _fail(
            late_leave_message,
            409,
            'payroll.payroll_confirm',
            run_id=run.id,
            extra={'rejected': True, 'worksheet_url': url_for('payroll.payroll_spreadsheet')},
        )

    # Issue #202: a Use Last Payroll review also cannot include worksheet
    # bonus/absence days or overtime entered after the review was prepared.
    from payroll_engine.services.payroll_service import refuse_last_run_for_worksheet_facts

    worksheet_message = refuse_last_run_for_worksheet_facts(
        run, _company_id(), current_user.id, current_user.email, request.remote_addr
    )
    if worksheet_message:
        return _fail(
            worksheet_message,
            409,
            'payroll.payroll_confirm',
            run_id=run.id,
            extra={'rejected': True, 'worksheet_url': url_for('payroll.payroll_spreadsheet')},
        )

    # Trust Architecture — check for blocking issues before approval
    from payroll_engine import models as trust_models
    from payroll_engine.exceptions import classify_exceptions

    exception_report = classify_exceptions(run.id, _company_id(), db, trust_models)
    if exception_report.has_blocking:
        blocking_titles = [i.title for i in exception_report.blocking_issues]
        message = (
            f'Cannot approve: {len(blocking_titles)} blocking issue(s): {"; ".join(blocking_titles[:3])}. '
            'Resolve them in the Payroll Review first.'
        )
        return _fail(message, 409, 'payroll.payroll_review_workspace', run_id=run.id)
    _log_step('blocking_check', step_start)
    step_start = time.perf_counter()

    # Accountant submits for owner approval
    effective_role = current_user.get_role_for_company(_company_id())
    if effective_role == 'accountant' and run.status == 'review':
        run.status = 'pending_approval'
        db.session.commit()
        if wants_json:
            return jsonify(
                {
                    'ok': True,
                    'outcome': 'pending_approval',
                    'run_id': run.id,
                    'redirect_url': url_for('payroll.payroll_runs'),
                    'message': 'Payroll submitted for owner approval.',
                }
            )
        flash('Payroll submitted for owner approval.', 'success')
        return redirect(url_for('payroll.payroll_runs'))

    # Issue #132: a missing TIN is never a quiet warning. The owner must
    # explicitly confirm the listed employees before the bypass is allowed.
    from payroll_engine.services.tin_compliance import (
        MISSING_TIN_REQUIREMENT,
        confirmation_matches,
        missing_tin_employees,
    )

    draft = PayrollDraft.query.filter_by(company_id=_company_id(), payroll_run_id=run.id).first()
    employees_data = draft.employee_data if draft else []
    # Issue #216: a row that relied on the saved bank account must not be
    # approved with a blank account if the employee's saved bank was removed
    # after the review was prepared.
    missing_bank_message = missing_saved_bank_message(_company_id(), employees_data)
    if missing_bank_message:
        return _fail(missing_bank_message, 409, 'payroll.payroll_confirm', run_id=run.id)
    missing_tin = missing_tin_employees(employees_data)
    if missing_tin and not confirmation_matches(request.form, missing_tin):
        names = ', '.join(f'{employee["name"]} ({employee["employee_id"]})' for employee in missing_tin)
        message = (
            f'Approval stopped: {len(missing_tin)} employee(s) have no TIN: {names}. '
            f'{MISSING_TIN_REQUIREMENT} Go back and add the TINs, or tick the confirmation to '
            'proceed without them.'
        )
        return _fail(message, 409, 'payroll.payroll_confirm', run_id=run.id)
    _log_step('tin_check', step_start)
    step_start = time.perf_counter()

    # The unique reservation and all payroll effects commit or roll back together.
    record = claim_approval(identity, _company_id(), current_user.id, run.id, run.version_id)
    if record is not None:
        return approval_replay(record, identity, current_user.id, as_json=wants_json)
    _log_step('claim_approval', step_start)
    step_start = time.perf_counter()

    # Handle FLAG overrides and check BLOCKs
    form_data = dict(request.form)
    form_data['_user_id'] = current_user.id
    blocks = apply_flag_overrides(run.id, form_data)
    if blocks:
        db.session.rollback()
        return _fail(
            'Cannot process: there are unresolved BLOCK issues.',
            409,
            'payroll.payroll_run_detail',
            run_id=run.id,
        )
    _log_step('flag_overrides', step_start)
    step_start = time.perf_counter()

    # Process payroll (single transaction) — with optimistic concurrency guard
    from sqlalchemy.orm.exc import StaleDataError

    try:
        result = process_payroll(
            run=run,
            company_id=_company_id(),
            user_id=current_user.id,
            user_email=current_user.email,
            request_ip=request.remote_addr,
            salary_credentials=request.form,
            missing_tin_confirmed=bool(missing_tin),
            actor_role=effective_role,
            authorized_for=request.form.get('authorized_for') or None,
        )
    except StaleDataError:
        db.session.rollback()
        return _fail(
            'Concurrency Conflict: This payroll period was modified by another user. Please refresh and try again.',
            409,
            'payroll.payroll_run_detail',
            run_id=run_id_int,
        )
    _log_step('process_payroll', step_start)
    step_start = time.perf_counter()

    if result.success:
        # The approval is committed. Reading notification data is best-effort:
        # a failure here must never turn an approved run into an error page.
        employees_data = []
        try:
            payslips = Payslip.query.filter_by(payroll_run_id=run.id, company_id=run.company_id).all()
            for ps in payslips:
                emp = ps.employee
                employees_data.append(
                    {
                        'employee_id': emp.employee_id if emp else None,
                        'payslip_id': ps.id,
                        'user_id': emp.user_id if emp else None,
                        'name': emp.name if emp else 'Employee',
                        'phone': emp.phone if emp else None,
                        'net': ps.net_pay,
                    }
                )
        except Exception as exc:
            logger.error(
                'approval_notification_data_failed run_id=%s error_type=%s',
                run.id,
                type(exc).__name__,
            )
            db.session.rollback()

        # Fire webhook (background thread, non-blocking)
        try:
            from payroll_engine.webhooks import fire_webhook

            fire_webhook(
                _company_id(),
                'payroll.approved',
                {
                    'run_id': run.id,
                    'reference': run.reference,
                    'employee_count': len(employees_data),
                    'total_net': float(sum(e.get('net', 0) for e in employees_data)),
                },
            )
        except Exception:
            pass
        _log_step('fire_webhook', step_start)
        step_start = time.perf_counter()

        # ONE post-commit notification path. Employee WhatsApps are gated by
        # the company opt-in and can never affect the approval outcome.
        try:
            from payroll_engine.notifications import notify_payroll_approved

            notify_payroll_approved(
                _company_id(),
                employees_data,
                run.reference or f'Run #{run.id}',
                run_id=run.id,
            )
        except Exception as exc:
            logger.error(
                'approval_notification_start_failed run_id=%s error_type=%s',
                run.id,
                type(exc).__name__,
            )
        _log_step('notify_thread_spawn', step_start)
        step_start = time.perf_counter()

        # Enqueue payslip PDF generation as ONE recoverable batch for the whole
        # run. The batch rows are committed before RQ is called; if Redis is
        # down, approval still succeeds and the run keeps pdf_pending=True.
        try:
            from payroll_engine.tasks import enqueue_run_pdfs

            dispatch = enqueue_run_pdfs(run, _company_id())
            logger.info(
                'approval_pdf_batch run_id=%s batch_id=%s state=%s jobs=%s',
                run.id,
                dispatch.batch_id,
                dispatch.state,
                dispatch.job_count,
            )
        except Exception as exc:
            logger.error(
                'approval_pdf_batch_failed run_id=%s error_type=%s',
                run.id,
                type(exc).__name__,
            )
            try:
                db.session.rollback()
                pending_run = PayrollRun.query.filter_by(id=run_id_int, company_id=_company_id()).first()
                if pending_run is not None:
                    pending_run.pdf_pending = True
                    db.session.commit()
            except Exception:
                db.session.rollback()
                logger.error('approval_pdf_pending_not_recorded run_id=%s', run_id_int)
        _log_step('enqueue_batch', step_start)

        trust_cache.invalidate_trust_cache(_company_id())
        return _approved(run, result.message)

    if result.error:
        message = 'Payroll approval failed. Please try again or contact support.'
        if wants_json:
            logger.error('approval_failed run_id=%s', run.id)
            return _fail(message, 500, 'payroll.payroll_review_workspace', run_id=run.id)
        log_and_flash_error(message, Exception(result.error))
    else:
        message = result.message
        if wants_json:
            if getattr(result, 'rejected', False):
                extra = {'rejected': True}
                if getattr(result, 'worksheet_url', None):
                    extra['worksheet_url'] = result.worksheet_url
                else:
                    extra['upload_url'] = url_for('payroll.payroll_upload')
                return _fail(message, 422, 'payroll.payroll_confirm', extra=extra, run_id=run.id)
            return _fail(
                message,
                422,
                'payroll.payroll_confirm' if result.redirect_to == 'confirm' else 'payroll.payroll_review_workspace',
                run_id=run.id,
            )
        flash(message, 'danger')
    if result.redirect_to == 'confirm':
        return redirect(url_for('payroll.payroll_confirm', run_id=run.id))
    session['approval_failed_run_id'] = run.id
    return redirect(url_for('payroll.payroll_review_workspace', run_id=run.id))


@payroll_bp.route('/payroll/<int:run_id>/status')
@login_required
@role_required('owner', 'accountant')
def payroll_status(run_id):
    """Lightweight JSON endpoint for post-timeout outcome checks.

    Returns only status and approved_at — no money figures and no tenant
    identifiers. The browser treats anything other than completed/locked as
    pending or unknown; it never declares "not approved" from absence of a
    confirmation (issue #161).
    """
    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()
    approved_at = run.approved_at.isoformat() if run.approved_at else None
    if approved_at and run.approved_at.tzinfo is None:
        # Stored as naive UTC; tell the browser so it renders local time.
        approved_at += 'Z'
    return jsonify(
        {
            'status': run.status,
            'approved_at': approved_at,
        }
    )


# --- Undo Approval ---


@payroll_bp.route('/payroll/<int:run_id>/undo-approval', methods=['POST'])
@login_required
@role_required('owner')
def undo_approval(run_id):
    """Explain why the existing approval cannot be safely undone."""
    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).with_for_update().first_or_404()

    if run.source == 'spreadsheet':
        flash(
            'Worksheet payroll needs a linked correction; undo is not supported yet. The approved records are preserved.',
            'warning',
        )
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    # Only completed runs can be undone
    if run.status != 'completed':
        flash('Only completed payroll runs can be undone.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    from payroll_engine.models import PayrollCorrection

    if PayrollCorrection.query.filter_by(company_id=run.company_id, payroll_run_id=run.id).first():
        flash('This payroll has linked corrections. Its approved payslips must be preserved.', 'warning')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    # Cannot undo if disbursement has started
    if run.disbursement_status not in ('pending',):
        flash('Cannot undo: disbursement has already started.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    # 1-hour window
    if not run.approved_at:
        flash('No approval timestamp found.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    elapsed = datetime.now(UTC).replace(tzinfo=None) - run.approved_at
    if elapsed > timedelta(hours=1):
        flash(
            f'Cannot undo: approval was {int(elapsed.total_seconds() / 60)} minutes ago. Undo window is 1 hour.',
            'danger',
        )
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    # Legacy approvals do not retain enough movement provenance or a draft to
    # reverse deductions safely. Keep the approved facts and use corrections.
    flash(
        'Undo is unavailable because consumed balances cannot be restored safely. Review payroll corrections.',
        'warning',
    )
    return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))


# --- Adjustment Payslips ---


def _correction_membership():
    membership = get_or_create_company_membership(current_user, _company_id())
    if membership is None or membership.role not in ('owner', 'accountant'):
        abort(403)
    if request.method == 'GET':
        # Persist the implicit legacy membership for read-only visits; write
        # routes keep it in the service transaction that follows.
        db.session.commit()
    return membership


@payroll_bp.route('/payroll/<int:run_id>/adjustment', methods=['POST'])
@login_required
@role_required('owner', 'accountant')
def create_adjustment(run_id):
    """Save an evidenced draft; explicit approval creates a payable delta."""
    _correction_membership()
    from decimal import Decimal, InvalidOperation

    from payroll_engine import models as adj_models
    from payroll_engine.services.adjustment_service import create_adjustment as svc_create_adjustment

    cid = _company_id()
    run = PayrollRun.query.filter_by(id=run_id, company_id=cid).first_or_404()
    if run.status not in ('completed', 'locked'):
        flash('Can only adjust completed or locked payroll runs.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    emp_id = request.form.get('employee_id')
    amount_str = request.form.get('amount', '0').strip()
    reason = request.form.get('reason', '').strip()
    adj_type = request.form.get('adjustment_type', 'addition').strip()

    if not emp_id or not amount_str or not reason:
        flash('Employee, amount, and reason are required.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    try:
        amount = Decimal(amount_str)
        if not amount.is_finite() or amount <= 0:
            raise ValueError('Amount must be positive')
    except (InvalidOperation, ValueError):
        flash('Amount must be a positive number.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    try:
        emp_id = int(emp_id)
    except (ValueError, TypeError):
        abort(400)
    emp = Employee.query.filter_by(id=emp_id, company_id=cid, is_deleted=False).first_or_404()

    result = svc_create_adjustment(
        db=db,
        models=adj_models,
        run_id=run_id,
        company_id=cid,
        employee_id=emp.id,
        adjustment_amount=amount,
        adjustment_type=adj_type,
        reason=reason,
        user_id=current_user.id,
        basic_salary=emp.basic_salary,
        source=request.form.get('source', ''),
        source_reference=request.form.get('source_reference', ''),
        effective_date=request.form.get('effective_date', ''),
    )

    if result.success:
        flash(
            f'Correction saved for {result.employee_name}. Review its status and amounts before approval.',
            'success',
        )
    else:
        flash(f'Adjustment failed: {result.error}', 'danger')

    return redirect(url_for('payroll.adjustment_summary', run_id=run.id))


@payroll_bp.route('/payroll/<int:run_id>/adjustments')
@login_required
@role_required('owner', 'accountant')
def adjustment_summary(run_id):
    """View all adjustments for a payroll run."""
    membership = _correction_membership()
    from payroll_engine import models as adj_models
    from payroll_engine.services.adjustment_service import get_adjustment_summary

    cid = _company_id()
    run = PayrollRun.query.filter_by(id=run_id, company_id=cid).first_or_404()
    summary = get_adjustment_summary(db, adj_models, run_id, cid)

    employees = Employee.query.filter_by(company_id=cid, is_deleted=False).order_by(Employee.name).all()

    return render_template(
        'payroll/adjustments.html',
        run=run,
        summary=summary,
        employees=employees,
        can_approve=membership.role == 'owner',
    )


@payroll_bp.route('/payroll/<int:run_id>/corrections/<int:correction_id>/<decision>', methods=['POST'])
@login_required
@role_required('owner')
def decide_correction(run_id, correction_id, decision):
    if _correction_membership().role != 'owner':
        abort(403)
    from payroll_engine import models
    from payroll_engine.services.adjustment_service import decide_adjustment

    if decision not in ('approve', 'reject'):
        abort(404)
    cid = _company_id()
    PayrollRun.query.filter_by(id=run_id, company_id=cid).first_or_404()
    models.PayrollCorrection.query.filter_by(id=correction_id, company_id=cid, payroll_run_id=run_id).first_or_404()
    result = decide_adjustment(db, models, run_id, cid, correction_id, current_user.id, approve=decision == 'approve')
    flash(
        'Correction ' + ('approved. It is now included in payable outputs.' if decision == 'approve' else 'rejected.')
        if result.success
        else result.error,
        'success' if result.success else 'danger',
    )
    return redirect(url_for('payroll.adjustment_summary', run_id=run_id))


@payroll_bp.route('/payroll/<int:run_id>/adjustment-bank-file')
@login_required
@role_required('owner', 'accountant')
def adjustment_bank_file(run_id):
    """Generate bank file for positive adjustment payslips."""
    _correction_membership()
    from payroll_engine import models as adj_models
    from payroll_engine.services.adjustment_service import generate_adjustment_bank_file

    cid = _company_id()
    run = PayrollRun.query.filter_by(id=run_id, company_id=cid).first_or_404()
    try:
        csv_bytes = generate_adjustment_bank_file(db, adj_models, run_id, cid)
    except ValueError as exc:
        flash(str(exc), 'danger')
        return redirect(url_for('payroll.adjustment_summary', run_id=run_id))

    if not csv_bytes:
        flash('No positive adjustments to generate bank file for.', 'info')
        return redirect(url_for('payroll.adjustment_summary', run_id=run_id))

    return Response(
        csv_bytes,
        mimetype='text/csv',
        headers={'Content-Disposition': f'attachment; filename=adjustments_{run.reference}.csv'},
    )


# --- Month-End Close ---


@payroll_bp.route('/payroll/<int:run_id>/close')
@login_required
@role_required('owner', 'accountant')
def month_end_close(run_id):
    """Month-end close workflow — guided sequence for accountants."""
    from payroll_engine import models as close_models
    from payroll_engine.services.month_close import build_month_end_close

    cid = _company_id()
    PayrollRun.query.filter_by(id=run_id, company_id=cid).first_or_404()
    close = build_month_end_close(db, close_models, run_id, cid, can_lock=current_user.role == 'owner')

    return render_template('payroll/month_close.html', close=close, run_id=run_id)


# --- Historical Payroll Import ---


@payroll_bp.route('/payroll/import', methods=['GET', 'POST'])
@login_required
@role_required('owner', 'accountant')
def historical_import():
    """
    Import historical payroll data from CSV.
    Allows accountants to bring in past months so YTD works from day one.

    CSV format: employee_id, month, year, basic_salary, allowances, gross, tax, pension, net
    """
    if request.method == 'POST':
        if 'file' not in request.files:
            flash('No file selected.', 'danger')
            return redirect(request.url)

        file = request.files['file']
        if file.filename == '' or not file.filename.lower().endswith('.csv'):
            flash('Please upload a CSV file.', 'danger')
            return redirect(request.url)

        try:
            import csv as csv_mod
            from io import StringIO

            from payroll_engine.security import prevent_csv_injection

            content_bytes = file.read().decode('utf-8-sig')

            # CSV injection protection
            safe_content = prevent_csv_injection(content_bytes)
            reader = csv_mod.DictReader(StringIO(safe_content))

            required_cols = {'employee_id', 'month', 'year', 'gross', 'tax', 'pension', 'net'}
            if not required_cols.issubset(set(reader.fieldnames or [])):
                missing = required_cols - set(reader.fieldnames or [])
                flash(f'Missing columns: {", ".join(missing)}', 'danger')
                return redirect(request.url)

            imported = 0
            skipped = 0
            errors = []
            excluded_entries = []
            rows_buffer = []  # Buffer all rows before committing

            from payroll_engine.services.start_date_eligibility import (
                no_eligible_message,
                partition_employees,
            )
            from payroll_engine.services.worksheet_review import month_end

            for i, row in enumerate(reader, 1):
                try:
                    emp_id = row['employee_id'].strip()
                    month = int(row['month'])
                    year = int(row['year'])
                    gross = Decimal(row['gross'])
                    tax = Decimal(row['tax'])
                    pension = Decimal(row['pension'])
                    net = Decimal(row['net'])
                    basic = Decimal(row.get('basic_salary', '0') or '0')
                    allowances = Decimal(row.get('allowances', '0') or '0')

                    # --- Validation ---
                    row_errors = []

                    if not (1 <= month <= 12):
                        row_errors.append(f'month must be 1-12, got {month}')
                    if not (2000 <= year <= 2100):
                        row_errors.append(f'year must be 2000-2100, got {year}')
                    if gross < 0:
                        row_errors.append('gross cannot be negative')
                    if tax < 0:
                        row_errors.append('tax cannot be negative')
                    if pension < 0:
                        row_errors.append('pension cannot be negative')
                    if net < 0:
                        row_errors.append('net cannot be negative')

                    # Find the employee
                    emp = Employee.query.filter_by(
                        employee_id=emp_id, company_id=_company_id(), is_deleted=False
                    ).first()
                    if not emp:
                        row_errors.append(f'Employee {emp_id} not found')

                    if row_errors:
                        for err in row_errors:
                            errors.append(f'Row {i}: {err}')
                        skipped += 1
                        continue

                    # Future hires are not paid in an earlier payroll month.
                    _eligible_emps, excluded = partition_employees(
                        [emp],
                        month_end(date(year, month, 1)),
                    )
                    if excluded:
                        excluded_entries.extend(excluded)
                        continue

                    # Check for duplicate
                    period_str = f'{year}-{month:02d}'
                    existing = PayrollRun.query.filter_by(
                        company_id=_company_id(), period=period_str, source='import'
                    ).first()

                    rows_buffer.append(
                        {
                            'emp': emp,
                            'emp_id': emp_id,
                            'month': month,
                            'year': year,
                            'gross': gross,
                            'tax': tax,
                            'pension': pension,
                            'net': net,
                            'basic': basic,
                            'allowances': allowances,
                            'period_str': period_str,
                            'existing': existing,
                        }
                    )
                    imported += 1

                except (ValueError, KeyError) as e:
                    errors.append(f'Row {i}: {e!s}')
                    skipped += 1

            # Rollback if >50% rows have errors
            if skipped > 0 and skipped > imported:
                db.session.rollback()
                flash(
                    f'Import aborted: {skipped} errors out of {imported + skipped} rows. Fix the CSV and try again.',
                    'danger',
                )
                for err in errors[:10]:
                    flash(err, 'warning')
                if len(errors) > 10:
                    flash(f'... and {len(errors) - 10} more errors.', 'warning')
                return redirect(request.url)

            # Guard: never mutate payslips on LOCKED runs — abort before any write
            locked_periods = sorted(
                {buf['period_str'] for buf in rows_buffer if buf['existing'] and buf['existing'].status == 'locked'}
            )
            if locked_periods:
                db.session.rollback()
                flash(
                    f'Import aborted: period(s) {", ".join(locked_periods)} are LOCKED. '
                    'Ask the owner to unlock them first.',
                    'danger',
                )
                return redirect(request.url)

            # Employer pension is 11% of salary (Proclamation 1268/2022).
            # The CSV carries the employee share only; derive the employer
            # share instead of writing 0 (which corrupted pension filings).
            from payroll_engine.pension import _get_rates, employer_pension

            def _employer_share(buf):
                base = buf['basic'] if buf['basic'] > 0 else buf['gross']
                rule_date = date(buf['year'], buf['month'], 1)
                _get_rates(rule_date)
                return employer_pension(base, rule_date)

            # Apply buffered rows
            created_runs = {}
            for buf in rows_buffer:
                if buf['existing']:
                    existing_payslip = Payslip.query.filter_by(
                        company_id=_company_id(), payroll_run_id=buf['existing'].id, employee_id=buf['emp'].id
                    ).first()
                    if existing_payslip:
                        existing_payslip.gross_salary = buf['gross']
                        existing_payslip.tax = buf['tax']
                        existing_payslip.employee_pension = buf['pension']
                        existing_payslip.employer_pension = _employer_share(buf)
                        existing_payslip.net_pay = buf['net']
                    else:
                        ps = Payslip(
                            payroll_run_id=buf['existing'].id,
                            employee_id=buf['emp'].id,
                            company_id=_company_id(),
                            gross_salary=buf['gross'],
                            tax=buf['tax'],
                            employee_pension=buf['pension'],
                            employer_pension=_employer_share(buf),
                            net_pay=buf['net'],
                        )
                        db.session.add(ps)
                else:
                    run = created_runs.get(buf['period_str'])
                    if run is None:
                        run = PayrollRun(
                            company_id=_company_id(),
                            run_date=date(buf['year'], buf['month'], 1),
                            status='completed',
                            source='import',
                            period=buf['period_str'],
                            reference='HIST-' + buf['period_str'],
                        )
                        db.session.add(run)
                        db.session.flush()
                        created_runs[buf['period_str']] = run

                    ps = Payslip(
                        payroll_run_id=run.id,
                        employee_id=buf['emp'].id,
                        company_id=_company_id(),
                        gross_salary=buf['gross'],
                        tax=buf['tax'],
                        employee_pension=buf['pension'],
                        employer_pension=_employer_share(buf),
                        net_pay=buf['net'],
                    )
                    db.session.add(ps)

            try:
                db.session.commit()
            except IntegrityError:
                # uq_company_period_active fired: a concurrent import created
                # the same company+period between our check and this commit.
                db.session.rollback()
                flash(
                    'Import aborted: another user imported one of these periods at the same time. '
                    'Review the runs list and retry with the remaining rows.',
                    'danger',
                )
                return redirect(url_for('payroll.payroll_runs'))
            trust_cache.invalidate_trust_cache(_company_id())

            if imported > 0:
                flash(f'Imported {imported} payroll records.', 'success')
            if excluded_entries:
                if imported == 0:
                    flash(no_eligible_message(excluded_entries), 'danger')
                else:
                    for entry in excluded_entries[:10]:
                        flash(f'Employee not included in this payroll month: {entry["reason"]}', 'warning')
                    if len(excluded_entries) > 10:
                        flash(f'... and {len(excluded_entries) - 10} more employee(s) left out.', 'warning')
            if errors:
                for err in errors[:5]:
                    flash(err, 'warning')
                if len(errors) > 5:
                    flash(f'... and {len(errors) - 5} more errors.', 'warning')

            return redirect(url_for('payroll.historical_import'))

        except ValueError as e:
            from payroll_engine.rule_errors import MissingPayrollRuleError, PayrollRuleLookupError

            db.session.rollback()
            if isinstance(e, (MissingPayrollRuleError, PayrollRuleLookupError)):
                flash(str(e), 'danger')
            else:
                log_and_flash_error('Could not process the import file.', e)
            return redirect(request.url)
        except Exception as e:
            db.session.rollback()
            log_and_flash_error('Could not process the import file.', e)
            return redirect(request.url)

    # GET — show import page with existing historical data
    page = request.args.get('page', 1, type=int)
    pagination = (
        PayrollRun.query.filter_by(company_id=_company_id(), source='import')
        .order_by(PayrollRun.run_date.desc())
        .paginate(page=page, per_page=20, error_out=False)
    )
    historical_runs = pagination.items

    return render_template(
        'historical_import.html',
        historical_runs=historical_runs,
        pagination=pagination,
        year=date.today().year,
    )


# --- Spreadsheet-Style Payroll Editor ---


def _current_advance(employee_id, company_id, period_start):
    """Current active advance amount for an employee in a period (Decimal 0 if none).

    Read before set_advance_assignment so the audit entry can record the
    before/after pair. Looks at the assignment the helper is about to retire.
    """
    from payroll_engine.models_payroll_elements import PayItemType, PayrollItemAssignment
    from payroll_engine.services.worksheet_review import month_end

    item = PayItemType.query.filter_by(company_id=company_id, key='advance').first()
    if item is None:
        return Decimal('0')
    row = PayrollItemAssignment.query.filter(
        PayrollItemAssignment.employee_id == employee_id,
        PayrollItemAssignment.company_id == company_id,
        PayrollItemAssignment.pay_item_type_id == item.id,
        PayrollItemAssignment.is_active.is_(True),
        PayrollItemAssignment.effective_date >= period_start,
        PayrollItemAssignment.effective_date <= month_end(period_start),
        # Rows left with effective_date > end_date by the old writer are
        # invalid in every month: never show or prefill them.
        db.or_(
            PayrollItemAssignment.end_date.is_(None),
            PayrollItemAssignment.end_date >= PayrollItemAssignment.effective_date,
        ),
    ).first()
    if row is None or row.fixed_amount is None:
        return Decimal('0')
    return Decimal(str(row.fixed_amount))


def set_advance_assignment(employee_id, company_id, advance, period_start, today, created_by=None):
    """Record a payroll advance as a PayrollItemAssignment.

    Replaces the old hardcoded `EmployeeDeduction(deduction_type='advance')`
    write. The item itself is resolved by key from the company catalog, so a
    company can rename or re-tax an advance without a code change; if the
    company has no 'advance' row yet we create one from the standard template
    so the spreadsheet keeps working for a freshly migrated company.

    An advance is a one-per-period deduction: any active valid assignment for
    this employee/item in the selected month is deactivated first, then
    re-created only if the new amount is positive. Deactivating (rather than
    deleting) keeps the audit trail. The new row starts on period_start so it
    belongs to the selected worksheet month only. Existing invalid rows
    (effective_date > end_date) are never shown, replaced or changed.
    """
    from payroll_engine.catalog import seed_company_catalog
    from payroll_engine.models_payroll_elements import PayItemType, PayrollItemAssignment
    from payroll_engine.services.worksheet_review import month_end

    item = PayItemType.query.filter_by(company_id=company_id, key='advance').first()
    if item is None:
        # Company predates catalog seeding: give it its whole catalog (same
        # single seeder as company creation), then resolve the item again.
        seed_company_catalog(company_id, commit=False)
        item = PayItemType.query.filter_by(company_id=company_id, key='advance').first()
        if item is None:
            # The company deliberately removed/renamed its advance item.
            return None

    # Retire this period's previous advance (soft delete -- keeps the trail).
    # Invalid legacy rows (effective_date > end_date) are left untouched.
    PayrollItemAssignment.query.filter(
        PayrollItemAssignment.employee_id == employee_id,
        PayrollItemAssignment.company_id == company_id,
        PayrollItemAssignment.pay_item_type_id == item.id,
        PayrollItemAssignment.is_active.is_(True),
        PayrollItemAssignment.effective_date >= period_start,
        PayrollItemAssignment.effective_date <= month_end(period_start),
        db.or_(
            PayrollItemAssignment.end_date.is_(None),
            PayrollItemAssignment.end_date >= PayrollItemAssignment.effective_date,
        ),
    ).update({'is_active': False}, synchronize_session=False)

    if advance is None or advance <= 0:
        return None

    a = PayrollItemAssignment(
        company_id=company_id,
        employee_id=employee_id,
        pay_item_type_id=item.id,
        fixed_amount=advance,
        tracking_mode='date_bounded',
        effective_date=period_start,
        end_date=month_end(period_start),
        is_active=True,
        created_by=created_by,
    )
    db.session.add(a)
    return a


@payroll_bp.route('/payroll/spreadsheet', methods=['GET', 'POST'])
@login_required
@role_required('owner', 'accountant')
def payroll_spreadsheet():
    """
    Spreadsheet-style payroll editor.
    Shows ALL employees in a single editable table.
    Accountant can edit overtime, absences, advances, and bonus inline.
    """
    from decimal import Decimal, InvalidOperation

    from payroll_engine.overtime import DEFAULT_MAX_HOURS_MONTH as MAX_OVERTIME_HOURS_MONTH
    from payroll_engine.services.worksheet import parse_changes, parse_period_start, save_inputs
    from payroll_engine.services.worksheet_review import lock_active_worksheet_run, refresh_open_review

    if request.method == 'POST':
        action = request.form.get('action', 'save')
        today = date.today()

        try:
            month_start, changes = parse_changes(request.form, _company_id(), today=today)
        except ValueError as error:
            db.session.rollback()
            flash(str(error), 'danger')
            return render_template('worksheet_error.html'), 400
        active_run = lock_active_worksheet_run(_company_id(), month_start)
        if active_run and active_run.status != 'review':
            flash('This payroll has already been submitted or completed. No worksheet changes were saved.', 'warning')
            return render_template('worksheet_error.html'), 409

        for change in changes:
            emp = Employee.query.filter_by(id=change['emp_id'], company_id=_company_id(), is_deleted=False).first()
            if not emp:
                abort(404)

            save_inputs(_company_id(), current_user.id, month_start, change)

            # Save overtime entries for this month.
            # Deterministic rule: spreadsheet owns exactly one row per employee/type/month at month_start.
            # Only replace the row at that date; employee-page entries at other dates are untouched.
            for ot_type, ot_key in [
                ('day', 'ot_day'),
                ('night', 'ot_night'),
                ('holiday', 'ot_holiday'),
                ('rest_day_holiday', 'ot_rest'),
            ]:
                try:
                    hours = Decimal(change[ot_key])
                except (InvalidOperation, ValueError):
                    hours = Decimal('0')

                OvertimeEntry.query.filter(
                    OvertimeEntry.employee_id == emp.id,
                    OvertimeEntry.company_id == _company_id(),
                    OvertimeEntry.overtime_type == ot_type,
                    OvertimeEntry.date == month_start,
                ).delete()

                if hours > 0:
                    ot = OvertimeEntry(
                        employee_id=emp.id,
                        company_id=_company_id(),
                        date=month_start,
                        hours=hours,
                        overtime_type=ot_type,
                    )
                    db.session.add(ot)

            # Save advance as a one-per-period payroll_item_assignment.
            try:
                advance = Decimal(change['advance'])
            except (InvalidOperation, ValueError):
                advance = Decimal('0')

            prev_advance = _current_advance(emp.id, _company_id(), month_start)
            set_advance_assignment(
                emp.id,
                _company_id(),
                advance,
                month_start,
                today,
                created_by=current_user.id,
            )
            create_audit_log(
                company_id=_company_id(),
                user_id=current_user.id,
                action='payroll.advance_saved',
                details={
                    'employee_id': emp.id,
                    'employee_name': emp.name,
                    'previous': str(prev_advance),
                    'new': str(advance),
                    'period_start': month_start.isoformat(),
                },
            )

        if changes:
            refresh_open_review(_company_id(), current_user.id, month_start)
        db.session.commit()
        trust_cache.invalidate_trust_cache(_company_id())

        if action == 'calculate':
            flash('Changes saved. Review calculations below.', 'success')
        else:
            flash(f'{len(changes)} employee records updated.', 'success')
        if month_start != today.replace(day=1):
            return redirect(url_for('payroll.payroll_spreadsheet', period_start=month_start.isoformat()))
        return redirect(url_for('payroll.payroll_spreadsheet'))

    # GET uses the same pure calculation that is frozen into a review.
    from payroll_engine.services.start_date_eligibility import partition_employees
    from payroll_engine.services.worksheet_review import calculate_rows, month_end

    # Allow selecting a month within the shared allowed range; fall back to current month.
    today = date.today()
    try:
        month_start = parse_period_start(request.args.get('period_start'), today=today)
    except ValueError:
        month_start = today.replace(day=1)
    employees = Employee.query.filter_by(company_id=_company_id(), is_deleted=False).order_by(Employee.id).all()
    rows, review_error = [], None
    excluded_employees = []
    if employees:
        _eligible_employees, excluded_employees = partition_employees(employees, month_end(month_start))
        try:
            snapshots = calculate_rows(_company_id(), month_start)
        except ValueError as error:
            snapshots, review_error = [], str(error)
        for snapshot in snapshots:
            emp = next(emp for emp in employees if emp.id == snapshot['employee_pk'])
            ot = {'day': Decimal('0'), 'night': Decimal('0'), 'holiday': Decimal('0'), 'rest_day_holiday': Decimal('0')}
            for entry in snapshot['worksheet_inputs']['overtime']:
                if entry.get('date') != month_start.isoformat():
                    continue
                ot[entry['type']] += Decimal(entry['hours'])
            rows.append(
                {
                    'emp': emp,
                    'bonus': Decimal(snapshot['worksheet_inputs']['bonus']),
                    'absence_days': snapshot['worksheet_inputs']['absence_days'],
                    'advance': _current_advance(emp.id, _company_id(), month_start),
                    'ot_day': ot['day'],
                    'ot_night': ot['night'],
                    'ot_holiday': ot['holiday'],
                    'ot_rest': ot['rest_day_holiday'],
                    'gross': Decimal(snapshot['gross']),
                    'tax': Decimal(snapshot['tax']),
                    'pension': Decimal(snapshot['pension_employee']),
                    'net': Decimal(snapshot['net']),
                    'exceeds_ot_limit': sum(ot.values()) > MAX_OVERTIME_HOURS_MONTH,
                }
            )
    return render_template(
        'payroll_spreadsheet.html',
        rows=rows,
        excluded_employees=excluded_employees,
        period_start=month_start,
        total_gross=sum((row['gross'] for row in rows), Decimal('0')),
        total_tax=sum((row['tax'] for row in rows), Decimal('0')),
        total_net=sum((row['net'] for row in rows), Decimal('0')),
        review_error=review_error,
        year=date.today().year,
    )


@payroll_bp.route('/payroll/spreadsheet/review', methods=['POST'])
@login_required
@role_required('owner', 'accountant')
def worksheet_review():
    from payroll_engine.services.worksheet import parse_period_start
    from payroll_engine.services.worksheet_review import create_review

    try:
        start = parse_period_start(request.form.get('period_start'), today=date.today())
    except ValueError as error:
        db.session.rollback()
        flash(str(error), 'danger')
        return render_template('worksheet_error.html'), 400
    refresh_id = request.form.get('refresh_run_id')
    try:
        if refresh_id is not None:
            refresh_id = int(refresh_id)
            if not 0 < refresh_id <= 2147483647:
                abort(404)
        run = create_review(_company_id(), current_user.id, start, refresh_id)
        db.session.commit()
    except ValueError as error:
        db.session.rollback()
        flash(str(error), 'danger')
        return render_template('worksheet_error.html'), 400
    except IntegrityError:
        db.session.rollback()
        flash('A payroll review already exists for this period. Open it from Payroll Runs.', 'warning')
        return redirect(url_for('payroll.payroll_runs'))
    flash('Saved payroll review opened. Approval uses these reviewed figures.', 'success')
    return redirect(url_for('payroll.payroll_review_workspace', run_id=run.id))


@payroll_bp.route('/payroll/runs/<int:run_id>/submit', methods=['POST'])
@login_required
@role_required('owner', 'accountant')
def submit_worksheet_review(run_id):
    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).with_for_update().first_or_404()
    if run.source != 'spreadsheet' or run.status != 'review':
        abort(409)
    run.status = 'pending_approval'
    create_audit_log(_company_id(), current_user.id, 'payroll.worksheet_submitted', {'run_id': run.id})
    db.session.commit()
    flash('Payroll submitted for owner approval. The reviewed amounts are preserved.', 'success')
    return redirect(url_for('payroll.payroll_review_workspace', run_id=run.id))


@payroll_bp.route('/payroll/spreadsheet/autosave', methods=['POST'])
@login_required
@role_required('owner', 'accountant')
@limiter.limit('30 per minute')
def payroll_spreadsheet_autosave():
    """Auto-save draft — accepts AJAX form data, returns JSON.

    Saves: overtime entries + advance deductions.
    Absences and bonus require 'Save & Recalculate' (affect payroll computation).
    """
    from decimal import Decimal, InvalidOperation

    from payroll_engine.services.worksheet import parse_changes
    from payroll_engine.services.worksheet_review import lock_active_worksheet_run, refresh_open_review

    today = date.today()
    try:
        month_start, changes = parse_changes(request.form, _company_id(), today=today)
    except ValueError as error:
        db.session.rollback()
        return jsonify({'status': 'error', 'message': str(error)}), 400
    saved = 0
    active_run = lock_active_worksheet_run(_company_id(), month_start)
    if active_run and active_run.status != 'review':
        return jsonify(
            {'status': 'error', 'message': 'This payroll was submitted or completed. Worksheet changes were not saved.'}
        ), 409

    for change in changes:
        emp = change['employee']

        # --- Overtime: delete existing at deterministic date, re-create if hours > 0 ---
        for ot_type, ot_key in [
            ('day', 'ot_day'),
            ('night', 'ot_night'),
            ('holiday', 'ot_holiday'),
            ('rest_day_holiday', 'ot_rest'),
        ]:
            val = change[ot_key]
            try:
                hours = Decimal(val)
            except (InvalidOperation, ValueError):
                hours = Decimal('0')

            OvertimeEntry.query.filter(
                OvertimeEntry.employee_id == emp.id,
                OvertimeEntry.company_id == _company_id(),
                OvertimeEntry.overtime_type == ot_type,
                OvertimeEntry.date == month_start,
            ).delete()

            if hours > 0:
                ot = OvertimeEntry(
                    employee_id=emp.id,
                    company_id=_company_id(),
                    date=month_start,
                    hours=hours,
                    overtime_type=ot_type,
                )
                db.session.add(ot)

        # --- Advance: retire this period's, re-create if amount > 0 ---
        advance_val = change['advance']
        try:
            advance = Decimal(advance_val)
        except (InvalidOperation, ValueError):
            advance = Decimal('0')

        prev_advance = _current_advance(emp.id, _company_id(), month_start)
        set_advance_assignment(
            emp.id,
            _company_id(),
            advance,
            month_start,
            today,
            created_by=current_user.id,
        )
        create_audit_log(
            company_id=_company_id(),
            user_id=current_user.id,
            action='payroll.advance_autosaved',
            details={
                'employee_id': emp.id,
                'employee_name': emp.name,
                'previous': str(prev_advance),
                'new': str(advance),
                'period_start': month_start.isoformat(),
            },
        )

        saved += 1

    if saved:
        refresh_open_review(_company_id(), current_user.id, month_start)
    db.session.commit()
    return jsonify(
        {
            'status': 'ok',
            'saved': saved,
            'timestamp': datetime.now(UTC).replace(tzinfo=None).isoformat(),
            'note': 'Overtime and advances saved. Absences/bonus require Save & Recalculate.',
        }
    )


@payroll_bp.route('/payroll/runs')
@login_required
def payroll_runs():
    """List payroll runs for the company."""
    page = request.args.get('page', 1, type=int)
    pagination = (
        PayrollRun.query.filter_by(company_id=_company_id())
        .order_by(PayrollRun.created_at.desc())
        .paginate(page=page, per_page=20, error_out=False)
    )
    return render_template('payroll_runs.html', runs=pagination.items, pagination=pagination, year=date.today().year)


@payroll_bp.route('/payroll/runs/<int:run_id>/lock', methods=['POST'])
@login_required
@role_required('owner')
def lock_payroll(run_id):
    """Lock a completed payroll run — prevents any further changes.

    Only owners can lock. Once locked, no new run can be created for the same period.
    """
    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()
    if run.status != 'completed':
        flash('Can only lock completed payroll runs.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))
    run.status = 'locked'
    run.locked_at = datetime.now(UTC).replace(tzinfo=None)
    run.locked_by = current_user.id
    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='payroll_locked',
        details={'run_id': run.id, 'period': run.period, 'reference': run.reference},
    )
    db.session.commit()
    trust_cache.invalidate_trust_cache(_company_id())
    flash(f'Period {run.period} is now locked. No further changes allowed.', 'success')
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(
            {'success': True, 'message': f'Period {run.period} is now locked.', 'run_id': run.id, 'status': 'locked'}
        )
    return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))


@payroll_bp.route('/payroll/runs/<int:run_id>/unlock', methods=['POST'])
@login_required
@role_required('owner')
def unlock_payroll(run_id):
    """Unlock a payroll run — allows corrections.

    Only owners can unlock. Use with caution — this removes the period protection.
    """
    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()
    if run.status != 'locked':
        flash('This run is not locked.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))
    reason = (request.form.get('reason') or '').strip()
    if not reason:
        flash('Enter a reason before unlocking this payroll run.', 'danger')
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'message': 'Enter a reason before unlocking this payroll run.'}), 400
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))
    run.status = 'completed'
    run.locked_at = None
    run.locked_by = None
    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='payroll_unlocked',
        details={'run_id': run.id, 'period': run.period, 'reference': run.reference, 'reason': reason},
    )
    db.session.commit()
    trust_cache.invalidate_trust_cache(_company_id())
    flash(f'Period {run.period} unlocked. You can now create a correction run.', 'warning')
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(
            {'success': True, 'message': f'Period {run.period} unlocked.', 'run_id': run.id, 'status': 'completed'}
        )
    return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))


@payroll_bp.route('/payroll/runs/<int:run_id>/disburse', methods=['POST'])
@login_required
@role_required('owner')
@idempotent
def mark_disbursed(run_id):
    """Mark a payroll run as disbursed (bank file sent to bank)."""
    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()
    if run.status not in ('completed', 'locked'):
        flash('Only completed or locked runs can be marked as disbursed.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    notes = request.form.get('notes', '').strip()
    if request.is_json:
        notes = (request.get_json() or {}).get('notes', '').strip()
    run.disbursement_status = 'disbursed'
    run.disbursed_at = datetime.now(UTC).replace(tzinfo=None)
    run.disbursed_by = current_user.id
    run.disbursement_notes = notes or None

    from payroll_engine.shared import create_audit_log, create_notification

    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='payroll_disbursed',
        details={'run_id': run.id, 'reference': run.reference, 'notes': notes},
    )
    create_notification(
        company_id=_company_id(),
        user_id=current_user.id,
        message=f'Payroll {run.reference} marked as disbursed.',
        type='info',
        link=f'/payroll/runs/{run.id}',
    )
    db.session.commit()

    flash(f'Payroll {run.reference} marked as disbursed. Bank file has been sent.', 'success')
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': True, 'message': f'Payroll {run.reference} marked as disbursed.', 'run_id': run.id})
    return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))


@payroll_bp.route('/payroll/runs/<int:run_id>/confirm-payment', methods=['POST'])
@login_required
@role_required('owner')
@idempotent
def confirm_payment(run_id):
    """Confirm that bank has processed the payment."""
    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()
    if run.disbursement_status != 'disbursed':
        flash('Can only confirm disbursed runs.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    run.disbursement_status = 'confirmed'

    from payroll_engine.shared import create_audit_log, create_notification

    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='payment_confirmed',
        details={'run_id': run.id, 'reference': run.reference},
    )
    create_notification(
        company_id=_company_id(),
        user_id=current_user.id,
        message=f'Payment confirmed for payroll {run.reference}.',
        type='success',
        link=f'/payroll/runs/{run.id}',
    )
    db.session.commit()

    flash(f'Payment confirmed for {run.reference}.', 'success')
    return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))


@payroll_bp.route('/payroll/<int:run_id>/disbursement')
@login_required
@role_required('owner', 'accountant')
def disbursement_progress(run_id):
    """Show disbursement progress for a completed payroll run."""

    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()

    if run.status not in ('completed', 'locked'):
        flash('Payroll must be completed before disbursement.', 'warning')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    payslips = Payslip.query.filter_by(payroll_run_id=run.id, company_id=run.company_id).all()

    from payroll_engine.bank_file import payment_channel, payment_rows_for_payslips

    # Use the same retained payment facts as the downloadable bank files.
    employees = []
    bank_summary = {}  # bank_key -> {'label': str, 'count': int, 'total': Decimal}

    bank_labels = {
        'cbe': 'Commercial Bank of Ethiopia (CBE)',
        'dashen': 'Dashen Bank',
        'awash': 'Awash Bank',
        'boa': 'Bank of Abyssinia',
        'telebirr': 'Telebirr / Mobile Wallet',
    }

    try:
        payments = payment_rows_for_payslips(payslips)
    except ValueError as exc:
        return render_template(
            'disbursement_progress.html',
            run=run,
            employees=[],
            total_net=Decimal('0'),
            bank_summary=[],
            payment_error=str(exc),
        )

    for payment in payments:
        bank_raw = (payment['bank'] or '').strip()
        bank_key = payment_channel(bank_raw)
        bank_display = bank_labels.get(bank_key, bank_key.title())

        employees.append(
            {
                'name': payment['name'],
                'employee_id': payment['id'],
                'bank_raw': bank_raw,
                'bank_key': bank_key,
                'bank_display': bank_display,
                'net': payment['net'],
                'payslip_id': payment['payslip_id'],
            }
        )

        if bank_key not in bank_summary:
            bank_summary[bank_key] = {
                'label': bank_display,
                'count': 0,
                'total': Decimal('0'),
            }
        bank_summary[bank_key]['count'] += 1
        bank_summary[bank_key]['total'] += payment['net']

    total_net = sum((e['net'] for e in employees), Decimal('0'))
    summary_list = sorted(bank_summary.items(), key=lambda x: x[1]['total'], reverse=True)

    return render_template(
        'disbursement_progress.html', run=run, employees=employees, total_net=total_net, bank_summary=summary_list
    )


@payroll_bp.route('/payroll/<int:run_id>/retry-pdfs', methods=['POST'])
@login_required
@role_required('owner', 'accountant')
def retry_pdf_batch(run_id):
    """Retry background payslip generation for an approved run (issue #161).

    The run keeps ONE active batch. Repeating this action reuses the same batch
    and job rows; it can never enqueue duplicate jobs. Nothing is lost when
    Redis is unavailable: the batch stays pending and can be retried later.
    """
    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()

    if run.status not in ('completed', 'locked'):
        flash('Payslip generation can only be retried for an approved run.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    from payroll_engine.tasks import enqueue_run_pdfs

    dispatch = enqueue_run_pdfs(run, _company_id())
    if dispatch.batch_id is None:
        flash('All payslips for this run already have PDFs.', 'info')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    if dispatch.state == 'unavailable':
        flash(
            'Payslip generation is unavailable right now. Nothing was lost; retry again shortly.',
            'warning',
        )
        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

    flash(f'Generating {dispatch.job_count} payslip(s) in the background.', 'success')
    return redirect(
        url_for(
            'payroll.batch_pdf_status',
            batch_id=dispatch.batch_id,
            run_id=run.id,
        )
    )


@payroll_bp.route('/payroll/<int:run_id>/retry-pdf/<int:payslip_id>', methods=['POST'])
@login_required
@role_required('owner', 'accountant')
def retry_pdf(run_id, payslip_id):
    """Retry PDF generation for a single payslip.

    Resets status to 'not_generated' and generates on-demand only when the
    queue state is safe (no pending batch, verified terminal job, or a
    positively never-sent batch with a missing queue record). Serialized with
    Retry/run downloads on the same per-run lock.
    """
    from payroll_engine.tasks import inline_regeneration_allowed, run_pdf_lock

    cid = _company_id()
    with run_pdf_lock(run_id):
        db.session.expire_all()
        run = PayrollRun.query.filter_by(id=run_id, company_id=cid).first_or_404()

        if run.status != 'completed':
            flash('Can only retry PDFs for completed runs.', 'danger')
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

        payslip = Payslip.query.filter_by(company_id=cid, id=payslip_id, payroll_run_id=run.id).first_or_404()

        if payslip.pdf_status == 'generated' and pdf_file_is_readable(payslip.pdf_file_path):
            flash('This payslip already has a PDF. No need to retry.', 'info')
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

        if not inline_regeneration_allowed(run):
            if not run.pdf_pending:
                run.pdf_pending = True
                db.session.commit()
            flash(
                'Payslip generation is still pending or the queue state cannot be verified. '
                'Nothing was lost; retry again shortly.',
                'warning',
            )
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

        emp = payslip.employee
        if not emp:
            flash('Employee not found for this payslip.', 'danger')
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

        # Reset status and generate on-demand
        payslip.pdf_status = 'not_generated'
        db.session.flush()

        try:
            _ensure_pdf(payslip, emp)
            db.session.commit()
            flash(f'PDF generated for {emp.name}.', 'success')
        except Exception as e:
            db.session.rollback()
            import logging

            logging.getLogger('payroll_engine').error('PDF retry failed for %s: %s', emp.name, e)
            flash(f'PDF generation failed for {emp.name}: {e}', 'danger')

        return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))


@payroll_bp.route('/payroll/register')
@login_required
@role_required('owner', 'accountant')
def payroll_register():
    """Display saved amounts from one approved run, including departed employees."""
    from payroll_engine.services.worksheet_review import published_row

    company_id = _company_id()
    approved = PayrollRun.query.filter_by(company_id=company_id).filter(PayrollRun.status.in_(['completed', 'locked']))
    if 'run_id' in request.args:
        run_id = request.args.get('run_id', type=int)
        if run_id is None:
            abort(400)
        run = approved.filter_by(id=run_id).first_or_404()
    else:
        run = approved.order_by(PayrollRun.run_date.desc(), PayrollRun.id.desc()).first()
        if run is None:
            flash('Approve a payroll before opening its register.', 'warning')
            return redirect(url_for('payroll.payroll_runs'))

    payslips = Payslip.query.filter_by(company_id=company_id, payroll_run_id=run.id).order_by(Payslip.id).all()
    rows = []
    legacy_identity = False
    for ps in payslips:
        try:
            snapshot = published_row(ps)
        except ValueError as exc:
            flash(str(exc), 'danger')
            return redirect(url_for('payroll.payroll_runs'))
        emp = Employee.query.with_deleted().filter_by(id=ps.employee_id, company_id=company_id).first()
        if emp is None:
            flash('The payroll employee record is missing. Contact support before exporting.', 'danger')
            return redirect(url_for('payroll.payroll_runs'))
        legacy_identity = legacy_identity or snapshot is None
        earnings = [item for item in (ps.line_items or []) if item.get('classification') == 'earning']
        basic = other = None
        if earnings:
            basic = sum(
                (Decimal(str(item['earned_amount'])) for item in earnings if item['item_key'] == 'basic_salary'),
                Decimal('0'),
            )
            other = sum(
                (Decimal(str(item['earned_amount'])) for item in earnings if item['item_key'] != 'basic_salary'),
                Decimal('0'),
            )
        rows.append(
            {
                'employee_id': snapshot['id'] if snapshot else emp.employee_id,
                'name': snapshot['name'] if snapshot else emp.name,
                'basic': basic,
                'other': other,
                'gross': ps.gross_salary,
                'pension': ps.employee_pension,
                'tax': ps.tax,
                'net': ps.net_pay,
            }
        )
    totals = {
        key: sum((row[key] for row in rows), Decimal('0')) if all(row[key] is not None for row in rows) else None
        for key in ('basic', 'other', 'gross', 'pension', 'tax', 'net')
    }
    return render_template(
        'payroll_register.html',
        rows=rows,
        company=db.session.get(Company, company_id),
        run=run,
        legacy_identity=legacy_identity,
        total_basic=totals['basic'],
        total_allow=totals['other'],
        total_gross=totals['gross'],
        total_pension=totals['pension'],
        total_tax=totals['tax'],
        total_net=totals['net'],
        period=format_ethiopian_period(run.run_date),
        year=run.run_date.year,
    )


@payroll_bp.route('/payroll/export')
@login_required
@role_required('owner', 'accountant')
def export_payroll_history():
    """Export completed payroll runs as CSV."""
    runs = (
        PayrollRun.query.filter_by(company_id=_company_id())
        .filter(PayrollRun.status.in_(['completed', 'locked']))
        .order_by(PayrollRun.run_date.desc())
        .all()
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            'Reference',
            'Period',
            'Run Date',
            'Status',
            'Employee Count',
            'Total Gross',
            'Total Tax',
            'Total Pension (Employee)',
            'Total Pension (Employer)',
            'Total Net',
            'Approved At',
            'Approved By',
        ]
    )
    for run in runs:
        payslips = Payslip.query.filter_by(payroll_run_id=run.id, company_id=run.company_id).all()
        total_gross = sum(p.gross_salary for p in payslips)
        total_tax = sum(p.tax for p in payslips)
        total_pension_emp = sum(p.employee_pension for p in payslips)
        total_pension_empr = sum(p.employer_pension for p in payslips)
        total_net = sum(p.net_pay for p in payslips)
        approver = db.session.get(User, run.approved_by) if run.approved_by else None
        writer.writerow(
            [
                run.reference or '',
                run.period or '',
                run.run_date.isoformat() if run.run_date else '',
                run.status,
                len(payslips),
                str(total_gross),
                str(total_tax),
                str(total_pension_emp),
                str(total_pension_empr),
                str(total_net),
                run.approved_at.isoformat() if run.approved_at else '',
                approver.email if approver else '',
            ]
        )

    output.seek(0)
    company = db.session.get(Company, _company_id())
    filename = f'payroll_history_{company.name}_{date.today().isoformat()}.csv'
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=filename,
    )


@payroll_bp.route('/payroll/payslips/export')
@login_required
@role_required('owner', 'accountant')
def export_payslips():
    """Export individual payslip details as CSV — one row per employee per payslip."""
    runs = (
        PayrollRun.query.filter_by(company_id=_company_id())
        .filter(PayrollRun.status.in_(['completed', 'locked']))
        .order_by(PayrollRun.run_date.desc())
        .all()
    )

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            'Period',
            'Run Reference',
            'Employee ID',
            'Employee Name',
            'Department',
            'Basic Salary',
            'Gross Salary',
            'Pension (Employee 7%)',
            'Pension (Employer 11%)',
            'Taxable Income',
            'Income Tax',
            'Total Deductions',
            'Net Pay',
            'Bank Account',
            'Payslip Type',
            'Status',
        ]
    )
    for run in runs:
        payslips = Payslip.query.filter_by(payroll_run_id=run.id, company_id=run.company_id).all()
        for ps in payslips:
            emp = ps.employee
            from payroll_engine.services.worksheet_review import published_row

            snapshot = published_row(ps)
            from payroll_engine.frozen_payslip import frozen_figures

            # Frozen month values only: taxable as approved (NULL on legacy
            # payslips -> blank, never re-derived), basic from the snapshot.
            fig = frozen_figures(ps)
            taxable = '' if fig['taxable'] is None else fig['taxable']
            total_deductions = (ps.employee_pension or 0) + (ps.tax or 0)
            basic = '' if fig['basic'] is None else fig['basic']
            if snapshot:
                total_deductions = ps.gross_salary - ps.net_pay
                basic = snapshot['basic']
            writer.writerow(
                [
                    run.period or '',
                    run.reference or '',
                    snapshot['id'] if snapshot else (emp.employee_id if emp else ''),
                    snapshot['name'] if snapshot else (emp.name if emp else ''),
                    snapshot['department'] if snapshot else (emp.department if emp else ''),
                    str(basic),
                    str(ps.gross_salary),
                    str(ps.employee_pension),
                    str(ps.employer_pension),
                    str(taxable),
                    str(ps.tax),
                    str(total_deductions),
                    str(ps.net_pay),
                    snapshot['bank'] if snapshot else ((emp.bank_account or emp.bank_or_telebirr or '') if emp else ''),
                    ps.payslip_type or 'regular',
                    run.status,
                ]
            )

    output.seek(0)
    company = db.session.get(Company, _company_id())
    filename = f'payslip_details_{company.name}_{date.today().isoformat()}.csv'
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=filename,
    )


def _payslip_archive_name(payslip, used_names):
    emp = payslip.employee
    if emp:
        arcname = f'payslip_{emp.employee_id}_{emp.name.replace(" ", "_")}.pdf'
    else:
        arcname = f'payslip_{payslip.id}.pdf'
    if arcname in used_names:
        arcname = f'payslip_{payslip.id}_{arcname}'
    used_names.add(arcname)
    return arcname


def _read_readable_pdf_bytes(path):
    """Return validated PDF bytes for *path*, or None when missing/damaged."""
    if not path:
        return None
    try:
        if not os.path.isfile(path):
            return None
        with open(path, 'rb') as handle:
            data = handle.read()
    except OSError:
        return None
    if not pdf_bytes_are_readable(data):
        return None
    return data


def _build_complete_payslip_zip(payslips, run=None, batch_id=None):
    """Return (zip_bytes_io, failures, regeneration_blocked).

    Every byte written to the ZIP is re-validated as a structurally complete
    PDF. Missing or unreadable files (for example after a restart with an
    empty upload folder) are regenerated from the stored payslip snapshot only
    when the run's queue state makes inline generation safe. If any payslip
    cannot be produced or read, no partial ZIP is returned. When regeneration
    is refused because the committed batch's queue state is active, missing,
    unknown or unavailable, nothing is modified and regeneration_blocked is
    True so callers leave the run pending.
    """
    from payroll_engine.tasks import inline_regeneration_allowed

    payslips = list(payslips)
    existing = [(payslip, _read_readable_pdf_bytes(payslip.pdf_file_path)) for payslip in payslips]
    if any(data is None for _payslip, data in existing) and not inline_regeneration_allowed(run, batch_id=batch_id):
        return None, [], True

    entries = []
    failures = []
    used_names = set()
    for payslip, data in existing:
        emp = payslip.employee
        if not emp:
            payslip.pdf_status = 'failed'
            failures.append((payslip, 'Employee not found for payslip'))
            continue
        try:
            if data is None:
                with db.session.begin_nested():
                    pdf_path = _ensure_pdf(payslip, emp)
                data = _read_readable_pdf_bytes(pdf_path)
                if data is None:
                    raise RuntimeError('Generated PDF file is missing or unreadable')
            elif payslip.pdf_status != 'generated':
                payslip.pdf_status = 'generated'
            entries.append((_payslip_archive_name(payslip, used_names), data))
        except Exception as exc:
            payslip.pdf_status = 'failed'
            failures.append((payslip, str(exc)[:500]))
            continue

    if failures or len(entries) != len(payslips):
        if not failures:
            failures.append((None, 'Not every payslip produced a PDF'))
        return None, failures, False

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        for arcname, data in entries:
            zf.writestr(arcname, data)
    buffer.seek(0)
    return buffer, [], False


@payroll_bp.route('/payroll/payslips/batch')
@login_required
@role_required('owner', 'accountant')
def batch_payslips():
    """
    Download all payslips for the latest payroll run as a ZIP file.
    Tries RQ background generation first; falls back to inline. Serialized on
    the per-run lock with Retry/other downloads that can start generation.
    """
    from payroll_engine.tasks import enqueue_run_pdfs, run_pdf_lock

    cid = _company_id()
    # Get the latest completed payroll run
    run = PayrollRun.query.filter_by(company_id=cid, status='completed').order_by(PayrollRun.created_at.desc()).first()

    if not run:
        flash('No completed payroll run found.', 'warning')
        return redirect(url_for('payroll.payroll_runs'))

    run_id = run.id
    with run_pdf_lock(run_id):
        db.session.expire_all()
        run = PayrollRun.query.filter_by(id=run_id, company_id=cid).populate_existing().first_or_404()

        payslips = Payslip.query.filter_by(payroll_run_id=run.id, company_id=run.company_id).order_by(Payslip.id).all()
        if not payslips:
            flash('No payslips found for this run.', 'warning')
            return redirect(url_for('payroll.payroll_runs'))

        # Status-only count: a missing file for a 'generated' payslip is a stale
        # cache and is regenerated inline by the ZIP builder below when the queue
        # state is safe, so a restart with an empty upload folder still returns
        # the full ZIP directly.
        uncached = sum(1 for ps in payslips if ps.pdf_status != 'generated')

        # Try the run's single recoverable RQ batch for uncached PDFs
        if uncached > 0:
            dispatch = enqueue_run_pdfs(run, cid)
            if dispatch.state in ('enqueued', 'active') and dispatch.batch_id and dispatch.job_count > 0:
                return redirect(url_for('payroll.batch_pdf_status', batch_id=dispatch.batch_id))
            # unavailable/complete: fall through to the inline fallback

        # Inline fallback (RQ unavailable or all cached)
        # CAP: 50 payslips max for inline generation in this route.
        # Above this threshold, users must configure Redis for background generation.
        # This prevents HTTP timeouts — 50 payslips × 28ms/PDF ≈ 1.4s (safe for gunicorn 120s timeout).
        if uncached > INLINE_PDF_CAP_BATCH:
            flash(
                f'{uncached} of {len(payslips)} payslips need PDF generation. '
                f'Download individual payslips to generate them, or configure Redis '
                f'for background generation.',
                'warning',
            )
            return redirect(url_for('payroll.payroll_runs'))

        zip_buffer, failures, blocked = _build_complete_payslip_zip(payslips, run=run)

        if blocked:
            db.session.rollback()
            if not run.pdf_pending:
                run.pdf_pending = True
                db.session.commit()
            flash(
                'Payslip generation is still pending or the queue state cannot be verified. '
                'No ZIP was downloaded; retry generation once the queue is reachable.',
                'warning',
            )
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

        if failures:
            from payroll_engine.tasks import _reconcile_run_batch, inline_regeneration_allowed

            run.pdf_pending = True
            if run.pdf_batch_id and inline_regeneration_allowed(run):
                _reconcile_run_batch(run.pdf_batch_id, run.company_id)
            else:
                db.session.commit()
            flash(
                f'{len(failures)} of {len(payslips)} payslip PDF(s) could not be generated. '
                f'No ZIP was downloaded; retry generation.',
                'danger',
            )
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

        # Inline generation recovered the queued work; keep the pending banner
        # only when some payslips still could not be generated (issue #161).
        remaining = sum(1 for ps in payslips if not pdf_file_is_readable(ps.pdf_file_path))
        if remaining:
            run.pdf_pending = True
            db.session.commit()
            flash(
                f'{remaining} of {len(payslips)} payslip PDF(s) are not readable. No ZIP was downloaded; retry generation.',
                'danger',
            )
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))
        if run.pdf_batch_id:
            from payroll_engine.tasks import _reconcile_run_batch, inline_regeneration_allowed

            if inline_regeneration_allowed(run):
                batch_id = run.pdf_batch_id
                _reconcile_run_batch(batch_id, run.company_id)
            else:
                # The queue state is active/unverified: leave the committed batch
                # pending and start no replacement work.
                run.pdf_pending = True
                db.session.commit()
        else:
            run.pdf_pending = False
            db.session.commit()

        company = db.session.get(Company, cid)
        filename = f'payslips_{company.name.replace(" ", "_")}_{run.run_date.strftime("%Y%m")}.zip'

        return send_file(
            zip_buffer,
            mimetype='application/zip',
            as_attachment=True,
            download_name=filename,
        )


_DISPLAY_CENT = Decimal('0.01')


def _display_money(value):
    """A stored money value as cents, or None when it cannot be read."""
    if value is None or value == '':
        return Decimal('0.00')
    try:
        return Decimal(str(value)).quantize(_DISPLAY_CENT, rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return None


def _payslip_deduction_view(payslip):
    """Display-only breakdown of the deductions saved on one payslip.

    Reads the stored leave reductions and ``deduction_details``; it never
    recalculates anything from earnings, tax or pension. Unreadable stored
    entries are flagged rather than silently dropped, so the screen can show
    a gap instead of plugging it.
    """
    lines = []
    malformed = False
    other = Decimal('0.00')

    for label, field in (
        ('Unpaid leave', 'unpaid_leave_reduction'),
        ('Sick leave', 'sick_leave_reduction'),
    ):
        amount = _display_money(getattr(payslip, field, None))
        if amount is None:
            malformed = True
            amount = Decimal('0.00')
        other += amount
        if amount > 0:
            lines.append({'label': label, 'amount': amount})

    details = getattr(payslip, 'deduction_details', None)
    if details:
        if not isinstance(details, list):
            malformed = True
        else:
            for detail in details:
                if not isinstance(detail, dict):
                    malformed = True
                    continue
                amount = _display_money(detail.get('amount'))
                if amount is None:
                    malformed = True
                    continue
                other += amount
                label = detail.get('label') or detail.get('type_label') or detail.get('type') or 'Deduction'
                lines.append({'label': str(label), 'amount': amount})

    figures = []
    for value in (payslip.gross_salary, payslip.tax, payslip.employee_pension, payslip.net_pay):
        money = _display_money(value)
        if money is None:
            malformed = True
            money = Decimal('0.00')
        figures.append(money)
    gross, tax, pension, net = figures

    other = other.quantize(_DISPLAY_CENT, rounding=ROUND_HALF_UP)
    difference = (gross - tax - pension - other - net).quantize(_DISPLAY_CENT, rounding=ROUND_HALF_UP)
    return {
        'payslip': payslip,
        'gross': gross,
        'tax': tax,
        'pension': pension,
        'other_deductions': other,
        'net': net,
        'lines': lines,
        'malformed': malformed,
        'difference': abs(difference) if abs(difference) > _DISPLAY_CENT else None,
    }


@payroll_bp.route('/payroll/runs/<int:run_id>')
@login_required
@role_required('owner', 'accountant')
def payroll_run_detail(run_id):
    """Show payroll run details."""
    run = PayrollRun.query.filter_by(id=run_id, company_id=_company_id()).first_or_404()
    unlock_history = [
        entry
        for entry in AuditLog.query.filter_by(company_id=_company_id(), action='payroll_unlocked')
        .order_by(AuditLog.timestamp.desc())
        .all()
        if isinstance(entry.details, dict) and entry.details.get('run_id') == run.id
    ]
    # Employer cost (issue #81): sum what each payslip's month actually cost
    # the company. A payslip whose stored gross is missing (legacy path)
    # reports None, so no total is shown rather than a partial one.
    from payroll_engine.frozen_payslip import employer_cost

    costs = [employer_cost(payslip) for payslip in run.payslips]
    total_employer_cost = round(sum(costs), 2) if costs and all(cost is not None for cost in costs) else None

    # Display only: sum the same stored figures the table shows so its totals
    # row always equals the rows above it. Employer pension stays out of this.
    deduction_views = [
        _payslip_deduction_view(payslip) for payslip in run.payslips if payslip.payslip_type == 'regular'
    ]
    deduction_totals = {
        key: sum((view[key] for view in deduction_views), Decimal('0.00')).quantize(
            _DISPLAY_CENT, rounding=ROUND_HALF_UP
        )
        for key in ('gross', 'tax', 'pension', 'other_deductions', 'net')
    }
    return render_template(
        'payroll_results.html',
        run=run,
        unlock_history=unlock_history,
        total_employer_cost=total_employer_cost,
        deduction_views=deduction_views,
        deduction_totals=deduction_totals,
        year=date.today().year,
    )


@payroll_bp.route('/payroll/runs/<int:run_id>/review')
@login_required
@role_required('owner', 'accountant')
def payroll_review_workspace(run_id):
    """Payroll Review Workspace — unified trust view.

    Combines: Story → Evidence → Issues → Resolution → Approval
    Each component is wrapped in try/except so one failure doesn't crash the page.
    """
    import logging

    logger = logging.getLogger('payroll_engine')

    cid = _company_id()
    run = PayrollRun.query.filter_by(id=run_id, company_id=cid).first_or_404()
    approval_failed = session.pop('approval_failed_run_id', None) == run.id and run.status in (
        'review',
        'pending_approval',
    )

    from payroll_engine import models as trust_models

    # Error tracking — each component fails independently
    errors = {}

    # 1. Change Summary — what changed
    change_summary = None
    try:
        change_summary = compute_change_summary(run_id, cid, db, trust_models)
    except Exception as e:
        logger.exception('Error computing change summary for run %d', run_id)
        errors['change_summary'] = str(e)

    # 2. Narrative — plain-English story
    narrative = 'Unable to load narrative.'
    try:
        if change_summary:
            narrative = generate_narrative(change_summary)
        else:
            narrative = 'No data available.'
    except Exception as e:
        logger.exception('Error generating narrative for run %d', run_id)
        errors['narrative'] = str(e)
        narrative = 'Unable to load narrative.'

    # 3. Evidence — trust signals
    evidence = None
    try:
        evidence = collect_evidence(run_id, cid, db, trust_models, change_summary)
    except Exception as e:
        logger.exception('Error collecting evidence for run %d', run_id)
        errors['evidence'] = str(e)

    # 4. Exceptions — issues with resolution
    exceptions = None
    sorted_issues = []
    can_approve = False
    try:
        exceptions = classify_exceptions(run_id, cid, db, trust_models, change_summary)
        sorted_issues = exceptions.sorted_issues()
        can_approve = exceptions.can_approve
    except Exception as e:
        logger.exception('Error classifying exceptions for run %d', run_id)
        errors['exceptions'] = str(e)
        can_approve = False  # Cannot approve if we can't verify issues

    from payroll_engine.models import Employee
    from payroll_engine.services.start_date_eligibility import partition_employees

    excluded_employees = []
    if run.status not in ('completed', 'locked'):
        period_end = month_end(run.run_date or date.today())
        _eligible_employees, excluded_employees = partition_employees(
            Employee.query.filter_by(company_id=cid, is_deleted=False).all(),
            period_end,
        )
    worksheet_rows = []
    total_employer_cost = None
    if run.source == 'spreadsheet':
        from payroll_engine.services.worksheet_review import display_rows

        draft = PayrollDraft.query.filter_by(company_id=cid, payroll_run_id=run.id).first()
        worksheet_rows = display_rows(draft.employee_data) if draft else []
        from payroll_engine.services.worksheet_review import review_evidence

        evidence = review_evidence(run, worksheet_rows)
        total_net = sum((row['net'] for row in worksheet_rows), Decimal('0'))
        # Employer cost (issue #81) — only shown when every row carries the
        # stored figure, so the screen never mixes real and missing amounts.
        from payroll_engine.services.worksheet_review import employer_cost_of

        employer_costs = [employer_cost_of(row) for row in worksheet_rows]
        total_employer_cost = (
            round(sum(employer_costs), 2)
            if worksheet_rows and all(cost is not None for cost in employer_costs)
            else None
        )
        from payroll_engine.ethiopian_calendar import format_ethiopian_period

        narrative = f'Saved payroll for {format_ethiopian_period(run.run_date)} includes {len(worksheet_rows)} employees with total net pay ETB {total_net:,.2f}. Approval preserves these amounts; no payment is sent.'
        can_approve = can_approve and evidence.ready_for_approval
    validation_results = PayrollValidationResult.query.filter_by(payroll_run_id=run.id).all()
    can_approve = (
        can_approve
        and not errors
        and not any(finding.severity == 'BLOCK' and not finding.overridden for finding in validation_results)
        and run.status in ('review', 'pending_approval')
    )
    return render_template(
        'payroll_review_workspace.html',
        worksheet_rows=worksheet_rows,
        excluded_employees=excluded_employees,
        total_employer_cost=total_employer_cost,
        run=run,
        narrative=narrative,
        evidence=evidence,
        exceptions=exceptions,
        sorted_issues=sorted_issues,
        change_summary=change_summary,
        validation_results=validation_results,
        can_approve=can_approve,
        component_errors=errors,
        approval_failed=approval_failed,
        year=date.today().year,
    )


@payroll_bp.route('/payroll/runs/<int:run_id>/filing')
@login_required
def filing_workspace(run_id):
    """Filing Workspace — guides month-end filing.

    Shows: Payroll → ERCA → Pension → Bank File → Submit
    """
    cid = _company_id()
    run = PayrollRun.query.filter_by(id=run_id, company_id=cid).first_or_404()

    from payroll_engine import models as trust_models

    workspace = build_filing_workspace(run_id, cid, db, trust_models)

    if not workspace:
        flash('Unable to build filing workspace.', 'danger')
        return redirect(url_for('payroll.payroll_run_detail', run_id=run_id))

    return render_template(
        'filing_workspace.html',
        run=run,
        workspace=workspace,
        company=db.session.get(Company, cid),
        year=date.today().year,
    )


@payroll_bp.route('/payroll/batch-pdf/<batch_id>/status')
@login_required
def batch_pdf_status(batch_id):
    """Show PDF generation progress for a batch.

    Returns HTML page with auto-refresh while the queue job is active.
    Once every payslip is generated, shows download link; when the queue
    reports failure/abandonment shows the existing Retry action.
    """
    from payroll_engine.tasks import (
        get_batch_jobs,
        get_batch_queue_state_for_run,
        get_batch_status,
    )

    cid = _company_id()
    status = get_batch_status(batch_id, company_id=cid)
    jobs = get_batch_jobs(batch_id, company_id=cid)

    requested_run_id = request.args.get('run_id', type=int)
    run = None
    if requested_run_id is not None:
        run = PayrollRun.query.filter_by(id=requested_run_id, company_id=cid).first()
    if run is None:
        run = PayrollRun.query.filter_by(company_id=cid, pdf_batch_id=batch_id).first()
    if run is None and jobs:
        run = (
            PayrollRun.query.join(Payslip, Payslip.payroll_run_id == PayrollRun.id)
            .filter(PayrollRun.company_id == cid, Payslip.id.in_([j['payslip_id'] for j in jobs]))
            .first()
        )
    run_id = run.id if run else None

    total = status.get('total', 0)
    generated = status.get('generated', 0)
    failed = status.get('failed', 0)
    queued = status.get('queued', 0)
    running = status.get('running', 0)
    all_done = total > 0 and generated == total and failed == 0 and queued == 0 and running == 0
    queue_state = get_batch_queue_state_for_run(run, batch_id)
    can_retry = bool(run_id and not all_done and queue_state in ('failed', 'finished', 'not_sent'))
    auto_refresh = bool(not all_done and queue_state == 'active')

    return render_template(
        'batch_pdf_status.html',
        batch_id=batch_id,
        status=status,
        jobs=jobs,
        all_done=all_done,
        run_id=run_id,
        queue_state=queue_state,
        can_retry=can_retry,
        auto_refresh=auto_refresh,
    )


@payroll_bp.route('/payroll/batch-pdf/<batch_id>/download')
@login_required
@role_required('owner', 'accountant')
def batch_pdf_download(batch_id):
    """Download the complete ZIP for an approved payroll run's batch.

    The ZIP always contains every payslip in the owning run, not only the
    rows that needed a retry. Missing or unreadable PDFs (for example after a
    restart with an empty upload folder) are regenerated from the stored
    payslip snapshot only when the queue state is safe. Serialized on the same
    per-run lock as Retry and other regeneration-capable downloads. If any
    payslip cannot be produced, no partial ZIP is sent.
    """
    from payroll_engine.models import PayslipGenerationJob
    from payroll_engine.tasks import _reconcile_run_batch, get_batch_jobs, inline_regeneration_allowed, run_pdf_lock

    cid = _company_id()
    jobs = get_batch_jobs(batch_id, company_id=cid)
    if not jobs:
        flash('Batch not found.', 'danger')
        return redirect(url_for('payroll.payroll_runs'))

    # Resolve the owning run through company-scoped payslip ids. After a
    # completed run is reconciled `run.pdf_batch_id` is cleared, so the batch
    # job rows are the durable link back to the run.
    payslip_ids = [j['payslip_id'] for j in jobs]
    batch_payslips = Payslip.query.filter(Payslip.company_id == cid, Payslip.id.in_(payslip_ids)).all()
    run = PayrollRun.query.filter_by(company_id=cid, pdf_batch_id=batch_id).first()
    if run is None:
        run_ids = {ps.payroll_run_id for ps in batch_payslips}
        if len(run_ids) == 1:
            run = PayrollRun.query.filter_by(company_id=cid, id=next(iter(run_ids))).first()
    if run is None:
        flash('Batch not found.', 'danger')
        return redirect(url_for('payroll.payroll_runs'))
    run_id = run.id

    with run_pdf_lock(run_id):
        db.session.expire_all()
        run = PayrollRun.query.filter_by(id=run_id, company_id=cid).populate_existing().first()
        if run is None:
            flash('Batch not found.', 'danger')
            return redirect(url_for('payroll.payroll_runs'))

        payslips = Payslip.query.filter_by(payroll_run_id=run.id, company_id=cid).order_by(Payslip.id).all()
        if not payslips:
            flash('No payslips found for this run.', 'warning')
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

        zip_buffer, failures, blocked = _build_complete_payslip_zip(payslips, run=run, batch_id=batch_id)

        if blocked:
            if not run.pdf_pending:
                run.pdf_pending = True
                db.session.commit()
            flash(
                'Payslip generation is still pending or the queue state cannot be verified. '
                'No ZIP was downloaded; retry generation once the queue is reachable.',
                'warning',
            )
            return redirect(url_for('payroll.batch_pdf_status', batch_id=batch_id, run_id=run.id))

        if failures:
            for failed_payslip, message in failures:
                if failed_payslip is None:
                    continue
                job = PayslipGenerationJob.query.filter_by(
                    company_id=cid, batch_id=batch_id, payslip_id=failed_payslip.id
                ).first()
                if job is not None:
                    job.status = 'failed'
                    job.error_message = str(message)[:500]
            run.pdf_pending = True
            if run.pdf_batch_id == batch_id and inline_regeneration_allowed(run, batch_id=batch_id):
                _reconcile_run_batch(batch_id, cid)
            else:
                db.session.commit()
            flash(
                f'{len(failures)} of {len(payslips)} payslip PDF(s) could not be generated. '
                f'No ZIP was downloaded; retry generation.',
                'danger',
            )
            if run.pdf_batch_id == batch_id:
                return redirect(url_for('payroll.batch_pdf_status', batch_id=batch_id, run_id=run.id))
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

        if run.pdf_batch_id == batch_id:
            if inline_regeneration_allowed(run, batch_id=batch_id):
                _reconcile_run_batch(batch_id, cid)
            else:
                # The queue state is active/unverified: never mark the batch
                # complete or start replacement work. All files in the ZIP were
                # validated, so the complete document is still safe to return.
                run.pdf_pending = True
                db.session.commit()
        else:
            db.session.commit()

        filename = f'payslips_batch_{batch_id[:8]}.zip'
        return send_file(
            zip_buffer,
            mimetype='application/zip',
            as_attachment=True,
            download_name=filename,
        )


@payroll_bp.route('/payroll/batch-pdf/<batch_id>/status.json')
@login_required
def batch_pdf_status_json(batch_id):
    """JSON status endpoint for programmatic polling.

    Returns: {queued, running, generated, failed, total, all_done}
    """
    from payroll_engine.tasks import get_batch_status

    status = get_batch_status(batch_id, company_id=_company_id())
    total = status.get('total', 0)
    status['all_done'] = bool(
        total > 0
        and status.get('generated', 0) == total
        and status.get('failed', 0) == 0
        and status.get('queued', 0) == 0
        and status.get('running', 0) == 0
    )
    return jsonify(status)


@payroll_bp.route('/payroll/runs/<int:run_id>/download')
@login_required
@role_required('owner', 'accountant')
def download_all_payslips(run_id):
    """Download all payslips for a run as a ZIP file.

    Tries RQ background generation first; falls back to inline. Never sends a
    partial ZIP: if any payslip PDF cannot be produced, the route refuses the
    download and leaves the run pending for a retry. Serialized on the same
    per-run lock as Retry and other regeneration-capable downloads.
    """
    from payroll_engine.tasks import enqueue_run_pdfs, run_pdf_lock

    cid = _company_id()
    with run_pdf_lock(run_id):
        db.session.expire_all()
        run = PayrollRun.query.filter_by(id=run_id, company_id=cid).populate_existing().first_or_404()

        payslips = run.payslips
        if not payslips:
            flash('No payslips found for this run.', 'warning')
            return redirect(url_for('payroll.payroll_run_detail', run_id=run_id))

        # Status-only count: missing files for 'generated' payslips are
        # regenerated inline by the ZIP builder below.
        uncached = sum(1 for p in payslips if p.pdf_status != 'generated')

        # Try the run's single recoverable RQ batch for uncached PDFs
        if uncached > 0:
            dispatch = enqueue_run_pdfs(run, cid)
            if dispatch.state in ('enqueued', 'active') and dispatch.batch_id and dispatch.job_count > 0:
                return redirect(url_for('payroll.batch_pdf_status', batch_id=dispatch.batch_id, run_id=run_id))
            # unavailable/complete: fall through to the inline fallback

        # Inline fallback (RQ unavailable or all cached)
        # CAP: 100 payslips max for inline generation in this route.
        # Above this, we warn but still proceed (unlike batch_payslips which blocks at 50).
        # 100 payslips × 28ms/PDF ≈ 2.8s — still within gunicorn timeout.
        if uncached > INLINE_PDF_CAP_DOWNLOAD:
            flash(
                f'{uncached} of {len(payslips)} payslips need PDF generation. '
                f'This may take a while. Consider configuring Redis for background generation.',
                'warning',
            )

        zip_buffer, failures, blocked = _build_complete_payslip_zip(payslips, run=run)

        if blocked:
            if not run.pdf_pending:
                run.pdf_pending = True
                db.session.commit()
            flash(
                'Payslip generation is still pending or the queue state cannot be verified. '
                'No ZIP was downloaded; retry generation once the queue is reachable.',
                'warning',
            )
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

        if failures:
            from payroll_engine.tasks import _reconcile_run_batch, inline_regeneration_allowed

            run.pdf_pending = True
            if run.pdf_batch_id and inline_regeneration_allowed(run):
                _reconcile_run_batch(run.pdf_batch_id, run.company_id)
            else:
                db.session.commit()
            flash(
                f'{len(failures)} of {len(payslips)} payslip PDF(s) could not be generated. '
                f'No ZIP was downloaded; retry generation.',
                'danger',
            )
            if run.pdf_batch_id:
                return redirect(url_for('payroll.batch_pdf_status', batch_id=run.pdf_batch_id, run_id=run.id))
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))

        # Inline generation recovered the queued work; keep the pending banner
        # only when some payslips still could not be generated (issue #161).
        remaining = sum(1 for p in payslips if not pdf_file_is_readable(p.pdf_file_path))
        if remaining:
            run.pdf_pending = True
            db.session.commit()
            flash(
                f'{remaining} of {len(payslips)} payslip PDF(s) are not readable. No ZIP was downloaded; retry generation.',
                'danger',
            )
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))
        if run.pdf_batch_id:
            from payroll_engine.tasks import _reconcile_run_batch, inline_regeneration_allowed

            if inline_regeneration_allowed(run):
                batch_id = run.pdf_batch_id
                _reconcile_run_batch(batch_id, run.company_id)
            else:
                # The queue state is active/unverified: leave the committed batch
                # pending and start no replacement work.
                run.pdf_pending = True
                db.session.commit()
        else:
            run.pdf_pending = False
            db.session.commit()

        return send_file(
            zip_buffer,
            mimetype='application/zip',
            as_attachment=True,
            download_name=f'payslips_run_{run_id}_{run.run_date}.zip',
        )


@payroll_bp.route('/payslips/<int:payslip_id>/download')
@login_required
@role_required('owner', 'accountant')
def download_payslip(payslip_id):
    """Download a single payslip PDF. Generates on-demand if not yet cached,
    only when the queue state makes inline generation safe, serialized on the
    per-run lock with Retry and other regeneration-capable downloads."""
    from payroll_engine.shared import get_tenant_or_404 as _gt404
    from payroll_engine.tasks import inline_regeneration_allowed, run_pdf_lock

    cid = _company_id()
    payslip = _gt404(Payslip, payslip_id)
    run = PayrollRun.query.filter_by(id=payslip.payroll_run_id, company_id=cid).first()
    if not run:
        # Payslip is same-company-verified above; a missing parent means data corruption.
        abort(404)
    run_id = run.id
    with run_pdf_lock(run_id):
        db.session.expire_all()
        run = PayrollRun.query.filter_by(id=run_id, company_id=cid).populate_existing().first()
        if not run:
            abort(404)
        payslip = (
            Payslip.query.filter_by(id=payslip.id, company_id=cid, payroll_run_id=run_id).populate_existing().first()
        )
        if not payslip:
            abort(404)
        already_ready = payslip.pdf_status == 'generated' and pdf_file_is_readable(payslip.pdf_file_path)
        if not already_ready and not inline_regeneration_allowed(run):
            if not run.pdf_pending:
                run.pdf_pending = True
                db.session.commit()
            flash(
                'Payslip generation is still pending or the queue state cannot be verified. '
                'Nothing was lost; retry again shortly.',
                'warning',
            )
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))
        try:
            pdf_path = _ensure_pdf(payslip, payslip.employee)
            db.session.commit()
            return send_file(pdf_path, as_attachment=True, download_name=f'payslip_{payslip.id}.pdf')
        except Exception as e:
            db.session.rollback()
            import logging

            logging.getLogger('payroll_engine').error('PDF generation failed for payslip %s: %s', payslip_id, e)
            flash(f'PDF generation failed: {e}', 'danger')
            return redirect(url_for('payroll.payroll_run_detail', run_id=run.id))
