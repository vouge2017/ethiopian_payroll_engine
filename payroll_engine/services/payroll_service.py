"""Payroll approval service.

Extracted from payroll_bp.py to separate business logic from HTTP handling.
The route handler handles auth/flash/redirects; this service handles the data.
"""

from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from payroll_engine import db
from payroll_engine.compliance import compute_compliance_score, period_bounds
from payroll_engine.constants import COMPANY_TEMPLATE_ITEM_KEYS, SYSTEM_ITEM_KEYS
from payroll_engine.models import (
    Company,
    Employee,
    PayrollDraft,
    PayrollRun,
    PayrollValidationResult,
    Payslip,
)
from payroll_engine.models_payroll_elements import PayrollItemAssignment
from payroll_engine.services.leave_reductions import calculate_leave_reductions
from payroll_engine.services.salary_changes import (
    SalaryChangeRefusedError,
    authorize_salary_change,
    check_salary_target,
    record_salary_refusal,
    salary_amount,
    salary_values,
    stage_salary_change,
)
from payroll_engine.shared import create_audit_log, create_notification


class ApprovalResult:
    """Result of a payroll approval attempt."""

    def __init__(
        self,
        success,
        message=None,
        error=None,
        employee_count=0,
        compliance_score=None,
        redirect_to=None,
        rejected=False,
        worksheet_url=None,
    ):
        self.success = success
        self.message = message
        self.error = error
        self.employee_count = employee_count
        self.compliance_score = compliance_score
        self.redirect_to = redirect_to  # 'detail', 'runs', or 'upload'
        self.rejected = rejected
        self.worksheet_url = worksheet_url


class ReviewedPayrollMismatchError(ValueError):
    """Raised when approval recalculation differs from the uploaded review."""


def _deduction_is_backfilled(employee_id, company_id, deduction):
    """True if this legacy deduction already has a backfilled assignment.

    The backfill never deletes legacy rows, so after it runs the same money
    exists twice: once as the EmployeeDeduction the bridge reads, once as the
    PayrollItemAssignment the engine reads. Applying both double-deducts the
    employee, so the bridge must skip any row the backfill has converted.
    """
    from payroll_engine.models_payroll_elements import PayrollItemAssignment

    tag = f'legacy_deduction:{getattr(deduction, "id", None)}'
    return PayrollItemAssignment.query.filter_by(company_id=company_id, legacy_source=tag).first() is not None


def _ensure_basic_assignment(employee, company_id):
    """Guarantee the employee has an active basic_salary assignment.

    Employee.basic_salary is authoritative; the assignment mirrors it because
    the elements engine uses assignments to include basic salary in gross.
    Gross is assembled ENTIRELY from assignments, so an employee that reaches
    the engine path with any assignment but no basic_salary row is paid their
    allowances and nothing else. Creating the employee (CSV import) or the
    backfill migration both produce that state, so this is enforced here
    rather than trusted to the caller.

    Idempotent; returns None when the company has no basic_salary item at all
    (the catalog is incomplete), in which case the engine simply omits it.
    """

    from payroll_engine.models_payroll_elements import PayItemType, PayrollItemAssignment

    amount = Decimal(str(employee.basic_salary or 0))
    if amount <= 0:
        return None

    item = PayItemType.query.filter_by(company_id=company_id, key=SYSTEM_ITEM_KEYS.BASIC_SALARY.value).first()
    if item is None:
        item = PayItemType.query.filter_by(company_id=None, key=SYSTEM_ITEM_KEYS.BASIC_SALARY.value).first()
    if item is None:
        return None

    existing = PayrollItemAssignment.query.filter_by(
        company_id=company_id,
        employee_id=employee.id,
        pay_item_type_id=item.id,
        is_active=True,
    ).all()
    if len(existing) > 1:
        raise ReviewedPayrollMismatchError(
            f'{employee.employee_id}: multiple active basic salary assignments exist. '
            'Reconcile them before approving payroll; no changes were saved.'
        )
    if existing:
        existing[0].fixed_amount = amount
        db.session.flush()
        return existing[0]

    a = PayrollItemAssignment(
        company_id=company_id,
        employee_id=employee.id,
        pay_item_type_id=item.id,
        fixed_amount=amount,
        is_active=True,
    )
    db.session.add(a)
    db.session.flush()
    return a


def _assert_review_matches_calculation(employee_data, gross, tax, employee_pension, employer_pension, net):
    """Reject CSV approval if recalculated money differs from what was reviewed."""
    # CSV parser output always includes tax_breakdown; Use Last Payroll rows
    # carry the explicit last_run_review marker. Older hand-built drafts
    # without either keep their established compatibility path.
    if 'tax_breakdown' not in employee_data and not employee_data.get('last_run_review'):
        return
    totals = {
        'gross': gross,
        'tax': tax,
        'pension_employee': employee_pension,
        'pension_employer': employer_pension,
        'net': net,
    }
    for key, actual in totals.items():
        reviewed = employee_data.get(key)
        if reviewed is None:
            raise ReviewedPayrollMismatchError(
                f'{employee_data.get("id", "Employee")}: the reviewed {key.replace("_", " ")} is missing. '
                'Refresh the payroll review before approving; no changes were saved.'
            )
        try:
            reviewed_amount = Decimal(str(reviewed))
        except (InvalidOperation, TypeError, ValueError) as error:
            raise ReviewedPayrollMismatchError(
                f'{employee_data.get("id", "Employee")}: the reviewed {key.replace("_", " ")} is invalid. '
                'Refresh the payroll review before approving; no changes were saved.'
            ) from error
        if not reviewed_amount.is_finite() or reviewed_amount != actual:
            raise ReviewedPayrollMismatchError(
                f'{employee_data.get("id", "Employee")}: recalculated {key.replace("_", " ")} '
                f'ETB {actual:.2f} does not match the reviewed amount ETB {reviewed_amount:.2f}. '
                'Refresh the payroll review before approving; no changes were saved.'
            )


def refuse_upload_run_for_late_leave(run, company_id, user_id, user_email, request_ip):
    """Refuse an uploaded CSV run when approved sick/unpaid leave appeared after upload.

    Rejects the run in a fresh transaction so it no longer blocks monthly
    worksheet preparation for the same month. Returns the clear refusal message,
    or None when the run has no late-leave conflict.
    """
    from payroll_engine.services.payroll_workflow import approved_leave_reasons

    draft = PayrollDraft.query.filter_by(payroll_run_id=run.id, company_id=company_id).first()
    rows = draft.employee_data if draft else []
    # Parsed CSV reviews carry tax_breakdown; 'Use Last Payroll' full rows carry
    # identity/preview keys without it. Hand-built legacy drafts used by older
    # tests have neither and keep their established approval-time leave path.
    is_preview_draft = any('tax_breakdown' in row or ('fayda_fin' in row and 'department' in row) for row in rows)
    if run.source == 'spreadsheet' or not is_preview_draft:
        return None
    reasons = approved_leave_reasons(company_id, [row.get('id') for row in rows], run.run_date or date.today())
    if not reasons:
        return None
    code = min(reasons)
    facts = ' and '.join(sorted(reasons[code]))
    message = (
        f'CSV payroll approval is refused: {facts} for {code} was approved after the payroll file was uploaded. '
        'Use the monthly worksheet review instead; this payroll run was rejected and no payslips were changed.'
    )
    run_id = run.id
    db.session.rollback()
    locked = PayrollRun.query.filter_by(id=run_id, company_id=company_id).with_for_update().populate_existing().first()
    if locked is not None and locked.status not in ('completed', 'locked', 'processing', 'rejected'):
        locked.status = 'rejected'
        create_audit_log(
            company_id,
            user_id,
            'payroll_rejected',
            {
                'run_id': run_id,
                'reason': 'approved_leave_after_upload',
                'employee_id': code,
                'facts': {key: sorted(value) for key, value in reasons.items()},
                'message': message,
                'approved_by': user_email,
                'approval_ip': request_ip,
            },
        )
        db.session.commit()
    return message


def refuse_last_run_for_worksheet_facts(run, company_id, user_id, user_email, request_ip):
    """Refuse a Use Last Payroll run when worksheet facts appeared after review.

    A saved worksheet bonus, saved worksheet absence days, or overtime entered
    in the pay month cannot be represented in a Use Last Payroll run. Reject
    the run in a fresh transaction so it no longer blocks monthly worksheet
    preparation for the same month, and return the clear refusal message (or
    None when the run is not a Use Last review or has no such facts).
    """
    from payroll_engine.services.payroll_workflow import worksheet_fact_reasons

    draft = PayrollDraft.query.filter_by(payroll_run_id=run.id, company_id=company_id).first()
    rows = draft.employee_data if draft else []
    if not any(isinstance(row, dict) and row.get('last_run_review') for row in rows):
        return None
    reasons = worksheet_fact_reasons(company_id, [row.get('id') for row in rows], run.run_date or date.today())
    if not reasons:
        return None
    code = min(reasons)
    facts = ' and '.join(sorted(reasons[code]))
    message = (
        f'Use Last Payroll approval is refused: the monthly worksheet now has {facts} for {code}, '
        'saved after the payroll review was prepared. Use the monthly worksheet review instead; '
        'this payroll run was rejected and no payslips were changed.'
    )
    run_id = run.id
    db.session.rollback()
    locked = PayrollRun.query.filter_by(id=run_id, company_id=company_id).with_for_update().populate_existing().first()
    if locked is not None and locked.status not in ('completed', 'locked', 'processing', 'rejected'):
        locked.status = 'rejected'
        create_audit_log(
            company_id,
            user_id,
            'payroll_rejected',
            {
                'run_id': run_id,
                'reason': 'worksheet_facts_after_review',
                'employee_id': code,
                'facts': {key: sorted(value) for key, value in reasons.items()},
                'message': message,
                'approved_by': user_email,
                'approval_ip': request_ip,
            },
        )
        db.session.commit()
    return message


def _ensure_general_allowance(employee, company_id):
    """Create a General Allowance assignment for a legacy CSV import row.

    The CSV carries one undifferentiated `allowances` number. Under the elements
    model gross is assembled from assignments. Employee.allowances is
    authoritative; its active General Allowance assignment mirrors that value.

    A zero allowance updates an existing assignment to zero but does not create
    a new assignment.
    """

    from payroll_engine.models_payroll_elements import PayItemType, PayrollItemAssignment

    amount = Decimal(str(employee.allowances or 0))

    item = PayItemType.query.filter_by(
        company_id=company_id, key=COMPANY_TEMPLATE_ITEM_KEYS.GENERAL_ALLOWANCE.value
    ).first()
    if item is None:
        return None

    existing = PayrollItemAssignment.query.filter_by(
        company_id=company_id,
        employee_id=employee.id,
        pay_item_type_id=item.id,
        is_active=True,
    ).all()
    if len(existing) > 1:
        raise ReviewedPayrollMismatchError(
            f'{employee.employee_id}: multiple active General Allowance assignments exist. '
            'Reconcile them before approving payroll; no changes were saved.'
        )
    if existing:
        existing[0].fixed_amount = amount
        db.session.flush()
        return existing[0]
    if amount <= 0:
        return None

    a = PayrollItemAssignment(
        company_id=company_id,
        employee_id=employee.id,
        pay_item_type_id=item.id,
        fixed_amount=amount,
        is_active=True,
    )
    db.session.add(a)
    db.session.flush()
    return a


def _build_units_input(emp_data):
    """Collect per-period units for rate_x_units pay items from a draft row.

    The engine resolves a key in this order (lock-in 4):
      1. assignment.units_field
      2. the pay item key itself
    So we pass through every unit-ish field the draft carries, keyed both by
    the raw field name and by a normalized alias, and let the engine match.

    Draft rows may supply:
      - 'units': {name: qty}                  explicit map (preferred)
      - 'overtime_hours' / 'ot_hours'        shorthand for the common case
    """
    units = {}

    explicit = emp_data.get('units')
    if isinstance(explicit, dict):
        for k, v in explicit.items():
            if v is None or v == '':
                continue
            units[str(k)] = v

    for field in ('overtime_hours', 'ot_hours'):
        if emp_data.get(field) not in (None, ''):
            units.setdefault(field, emp_data[field])
            units.setdefault('overtime', emp_data[field])

    return units or None


def _decline_balances(employee_id, company_id, deduction_details):
    """Decrement remaining_balance on declining deductions after a run.

    Legacy deduction IDs and assignment IDs belong to separate ledgers;
    an assignment detail must never consume a legacy row with the same ID.
    The caller owns the approval guard, row lock and transaction. This helper
    is not independently idempotent.
    """

    from payroll_engine.models import EmployeeDeduction
    from payroll_engine.models_payroll_elements import PayrollItemAssignment

    # New-model rows: match on the item key we recorded in the detail dict.
    for detail in deduction_details or []:
        item_key = detail.get('item_key')
        if not item_key:
            continue
        amount = Decimal(str(detail.get('amount') or 0))
        if amount <= 0:
            continue
        rows = PayrollItemAssignment.query.filter_by(
            company_id=company_id,
            employee_id=employee_id,
            tracking_mode='declining',
            is_active=True,
        ).all()
        for a in rows:
            if a.item_type and a.item_type.key == item_key and a.remaining_balance is not None:
                a.remaining_balance = max(Decimal('0'), a.remaining_balance - amount)
                if a.remaining_balance <= 0:
                    a.is_active = False
                break

    # Legacy bridge rows carry their id in the detail dict.
    # Older legacy payloads lack a discriminator; preserve that contract,
    # but exclude both explicit assignment flags and assignment identities.
    by_id = {
        d['id']: d
        for d in (deduction_details or [])
        if d.get('id') and d.get('legacy', True) and not d.get('assignment_id')
    }
    if not by_id:
        return
    legacy = EmployeeDeduction.query.filter(
        EmployeeDeduction.employee_id == employee_id,
        EmployeeDeduction.company_id == company_id,
        EmployeeDeduction.tracking_mode == 'declining',
    ).all()
    for ded in legacy:
        detail = by_id.get(ded.id)
        if not detail or ded.remaining_balance is None:
            continue
        amount = Decimal(str(detail.get('amount') or 0))
        if amount <= 0:
            continue
        ded.remaining_balance = max(Decimal('0'), ded.remaining_balance - amount)
        if ded.remaining_balance <= 0:
            ded.is_active = False


def _missing_bank_rows(company_id, employees_data):
    """Return (row, employee) pairs for saved-bank rows with no current bank."""
    reliant_rows = [
        row
        for row in (employees_data or [])
        if isinstance(row, dict) and '_bank_file_supplied' in row and not row.get('_bank_file_supplied')
    ]
    if not reliant_rows:
        return []

    codes = sorted({str(row.get('id') or '').strip() for row in reliant_rows if str(row.get('id') or '').strip()})
    employees = {}
    if codes:
        employees = {
            employee.employee_id: employee
            for employee in Employee.query.filter(
                Employee.company_id == company_id,
                Employee.employee_id.in_(codes),
                Employee.is_deleted.is_(False),
            ).all()
        }

    missing = []
    seen = set()
    for row in reliant_rows:
        code = str(row.get('id') or '').strip()
        employee = employees.get(code)
        saved_bank = ''
        if employee is not None:
            saved_bank = str(employee.bank_account or employee.bank_or_telebirr or '').strip()
        if saved_bank:
            continue
        key = code or str(row.get('name') or '')
        if key in seen:
            continue
        seen.add(key)
        missing.append((row, employee))
    return missing


def _missing_bank_label(row, employee):
    code = str(row.get('id') or '').strip()
    name = str(row.get('name') or (employee.name if employee is not None else '') or 'Unknown').strip()
    return f'{name} ({code})' if code and code not in name else name


def missing_saved_bank_message(company_id, employees_data):
    """Return a refusal when a row's previously used saved bank is now gone.

    Issue #216: a row without a non-blank file-supplied bank_or_telebirr uses
    the employee's saved account. Only rows that actually carried that saved
    account when the review was prepared (their stored bank is non-blank) get
    this removed-account message. Rows that never had a saved bank use the
    normal missing-bank refusal instead.
    """
    removed = [
        (row, employee)
        for row, employee in _missing_bank_rows(company_id, employees_data)
        if str(row.get('bank', '') or '').strip()
    ]
    if not removed:
        return None
    missing = [f"No bank/Telebirr details for '{_missing_bank_label(row, employee)}'" for row, employee in removed]
    return (
        'Approval stopped: '
        + '; '.join(missing)
        + '. These rows used the saved bank account, but the employee no longer has one. '
        'Add a bank account or Telebirr number, or re-upload with bank_or_telebirr.'
    )


def missing_bank_refusal_message(company_id, employees_data):
    """Return the normal missing-bank refusal for rows with no bank to pay."""
    missing_rows = _missing_bank_rows(company_id, employees_data)
    if not missing_rows:
        return None
    missing = [f"No bank/Telebirr details for '{_missing_bank_label(row, employee)}'" for row, employee in missing_rows]
    return (
        'Approval stopped: '
        + '; '.join(missing)
        + '. Add a bank account or Telebirr number, or re-upload with bank_or_telebirr.'
    )


def apply_flag_overrides(run_id, form_data):
    """Apply FLAG overrides from form data. Returns list of unresolved BLOCKs."""
    flags = PayrollValidationResult.query.filter_by(payroll_run_id=run_id, severity='FLAG').all()

    for i, flag in enumerate(flags):
        override_key = f'override_{i}'
        reason_key = f'reason_{i}'
        if form_data.get(override_key):
            flag.overridden = True
            flag.override_reason = form_data.get(reason_key, '')
            flag.overridden_by = form_data.get('_user_id')

    db.session.flush()

    # Check for unresolved BLOCKs
    blocks = (
        PayrollValidationResult.query.filter_by(payroll_run_id=run_id, severity='BLOCK')
        .filter(PayrollValidationResult.overridden.is_(False) | PayrollValidationResult.overridden.is_(None))
        .all()
    )

    return blocks


def process_payroll(
    run,
    company_id,
    user_id,
    user_email,
    request_ip,
    *,
    salary_credentials=None,
    missing_tin_confirmed=False,
    actor_role=None,
    authorized_for=None,
):
    """
    Process an approved payroll run. Single transaction — all or nothing.

    Args:
        run: PayrollRun instance (already locked with FOR UPDATE)
        company_id: Company ID
        user_id: User ID of approver
        user_email: User email (for audit log)
        request_ip: Request IP (for audit log)
        salary_credentials: Reason, note and password when the import changes salary
        missing_tin_confirmed: The owner explicitly accepted the listed missing TINs
        actor_role: Effective company role of the approver, for the bypass audit
        authorized_for: Optional person the approver is authorizing on behalf of

    Returns:
        ApprovalResult
    """
    if run.company_id != company_id:
        db.session.rollback()
        return ApprovalResult(success=False, message='Payroll run not found.', redirect_to='runs')
    draft = PayrollDraft.query.filter_by(payroll_run_id=run.id, company_id=company_id).first()
    if not draft:
        db.session.rollback()
        return ApprovalResult(
            success=False,
            message='Payroll data not found. The draft may have been deleted. Please re-upload the CSV.',
            redirect_to='upload',
        )

    if run.status in ('completed', 'locked', 'processing'):
        db.session.rollback()
        return ApprovalResult(
            success=False,
            message=f'Payroll run #{run.id} is already {run.status} and cannot be reprocessed.',
            redirect_to='runs',
        )

    employees_data = draft.employee_data

    late_leave_message = refuse_upload_run_for_late_leave(run, company_id, user_id, user_email, request_ip)
    if late_leave_message:
        return ApprovalResult(
            success=False,
            message=late_leave_message,
            redirect_to='confirm',
            rejected=True,
            worksheet_url='/payroll/spreadsheet',
        )

    worksheet_message = refuse_last_run_for_worksheet_facts(run, company_id, user_id, user_email, request_ip)
    if worksheet_message:
        return ApprovalResult(
            success=False,
            message=worksheet_message,
            redirect_to='confirm',
            rejected=True,
            worksheet_url='/payroll/spreadsheet',
        )

    from payroll_engine.pension import _get_rates
    from payroll_engine.tax import _get_brackets_and_relief

    try:
        rule_date = run.run_date
        if run.source == 'spreadsheet':
            from payroll_engine.services.worksheet_review import month_end

            rule_date = month_end(rule_date)
        _get_brackets_and_relief(rule_date)
        _get_rates(rule_date)
    except ValueError as error:
        db.session.rollback()
        return ApprovalResult(success=False, message=str(error), redirect_to='detail')

    # Issue #132: exactly one audit row per confirmed missing-TIN bypass. It is
    # added to the same transaction as the payroll effects, so a failure rolls
    # back both the approval and the claim that a bypass was accepted.
    if missing_tin_confirmed:
        from payroll_engine.services.tin_compliance import missing_tin_employees, record_missing_tin_bypass

        missing_tin = missing_tin_employees(employees_data)
        if missing_tin:
            record_missing_tin_bypass(
                run=run,
                company_id=company_id,
                user_id=user_id,
                user_email=user_email,
                actor_role=actor_role,
                employees=missing_tin,
                request_ip=request_ip,
                authorized_for=authorized_for,
            )

    if run.source == 'spreadsheet':
        from payroll_engine.services.worksheet_review import apply_approved_rows

        try:
            apply_approved_rows(run, company_id, employees_data)
            run.status = 'completed'
            run.approved_by = user_id
            run.approved_at = datetime.now(UTC).replace(tzinfo=None)
            run.approval_ip = request_ip
            create_audit_log(
                company_id,
                user_id,
                'payroll_run_completed',
                {
                    'run_id': run.id,
                    'employee_count': len(employees_data),
                    'approved_by': user_email,
                    'approval_ip': request_ip,
                    'source': 'spreadsheet',
                    'total_net': str(sum(Decimal(row['net']) for row in employees_data)),
                },
            )
            create_notification(
                company_id=company_id,
                user_id=user_id,
                message=f'Payroll approved for {len(employees_data)} employees. Payment is still pending.',
                type='success',
                link=f'/payroll/runs/{run.id}',
            )
            # Delivery intent is part of the approval transaction. The route
            # dispatches the single PDF batch after this commit; if it dies
            # first, the run still shows "Payslips pending, retry".
            run.pdf_pending = True
            # Retain the reviewed facts for lazy PDFs, workers and exports.
            db.session.commit()
        except ValueError as error:
            db.session.rollback()
            return ApprovalResult(success=False, message=str(error), redirect_to='detail')
        except Exception as error:
            db.session.rollback()
            return ApprovalResult(success=False, error=str(error), redirect_to='detail')
        return ApprovalResult(
            success=True,
            message='Payroll approved. Payslips and bank files are ready to generate; payment is still pending.',
            employee_count=len(employees_data),
            redirect_to='detail',
        )

    try:
        run.status = 'processing'
        run.approved_by = user_id
        run.approved_at = datetime.now(UTC).replace(tzinfo=None)
        run.approval_ip = request_ip

        # Batch-fetch existing employees to avoid N+1 queries
        emp_ids = [emp_data['id'] for emp_data in employees_data]
        existing_emps = (
            Employee.query.filter(
                Employee.company_id == company_id,
                Employee.employee_id.in_(emp_ids),
                Employee.is_deleted == False,
            )
            .order_by(Employee.id)
            .with_for_update()
            .populate_existing()
            .all()
        )
        emp_by_eid = {e.employee_id: e for e in existing_emps}

        from payroll_engine.services.start_date_eligibility import (
            coerce_start_date,
            month_end,
            partition_rows_for_saved,
        )

        approval_period_end = month_end(run.run_date or date.today())
        _eligible_rows, stale_rows = partition_rows_for_saved(employees_data, existing_emps, approval_period_end)
        if stale_rows:
            reasons = ' '.join(entry['reason'] for entry in stale_rows)
            run_id = run.id
            rejected_reasons = [entry['reason'] for entry in stale_rows]
            db.session.rollback()
            # The rollback released the approval row lock. Re-read the run
            # under a fresh row lock and only record the rejection if another
            # transaction has not already moved it forward.
            rejected_run = (
                PayrollRun.query.filter_by(id=run_id, company_id=company_id)
                .with_for_update()
                .populate_existing()
                .first()
            )
            rejected = rejected_run is not None and rejected_run.status not in (
                'completed',
                'locked',
                'processing',
                'rejected',
            )
            if rejected:
                rejected_run.status = 'rejected'
                create_audit_log(
                    company_id,
                    user_id,
                    'payroll_rejected',
                    {
                        'run_id': run_id,
                        'reason': 'start_date_eligibility',
                        'reasons': rejected_reasons,
                        'approved_by': user_email,
                        'approval_ip': request_ip,
                    },
                )
                db.session.commit()
            else:
                db.session.rollback()
            prefix = (
                f'Payroll approval is blocked because the prepared payroll includes employees who are no longer '
                f'eligible: {reasons} '
            )
            if rejected:
                return ApprovalResult(
                    success=False,
                    message=(
                        prefix + 'This payroll run was rejected. Upload the payroll again to prepare a fresh '
                        'review. No payslips or balances were changed.'
                    ),
                    redirect_to='confirm',
                    rejected=True,
                )
            return ApprovalResult(
                success=False,
                message=(
                    prefix + 'This payroll run was not changed by this request because its status changed during '
                    'approval. Refresh and check the run before uploading the payroll again.'
                ),
                redirect_to='detail',
            )

        # Issue #216: a row whose saved bank account is gone cannot be
        # approved. A row that never had a saved bank uses the normal
        # missing-bank refusal. Refuse before any employee, payslip or run
        # change is written.
        missing_bank_message = missing_saved_bank_message(company_id, employees_data)
        if not missing_bank_message:
            missing_bank_message = missing_bank_refusal_message(company_id, employees_data)
        if missing_bank_message:
            db.session.rollback()
            return ApprovalResult(success=False, message=missing_bank_message, redirect_to='confirm')

        # The spreadsheet approval path may auto-create employees that are not
        # on file yet. Check the whole set of new employees against the plan cap
        # before creating any of them.
        new_employee_ids = [emp_data['id'] for emp_data in employees_data if emp_data['id'] not in emp_by_eid]
        if new_employee_ids:
            from payroll_engine.billing import check_employee_slot

            company = db.session.get(Company, company_id)
            if company is not None:
                slot_ok, slot_error = check_employee_slot(company, requested=len(new_employee_ids))
                if not slot_ok:
                    db.session.rollback()
                    return ApprovalResult(success=False, message=slot_error, redirect_to='detail')

        # --- Compute leave reductions from actual Leave records ---
        # The draft has stale values; real leave data at approval time uses the
        # same shared calculation as the monthly worksheet (issue #201).
        from payroll_engine.models import EmployeeDeduction

        # A delayed approval must use the selected run date, not the click date.
        today = run.run_date or date.today()
        month_start = today.replace(day=1)

        leave_reductions = {
            emp.id: calculate_leave_reductions(emp, month_start, today, period_end=today) for emp in existing_emps
        }

        # Pre-compute active deductions (advances, loans, etc.) per employee
        active_deductions = {}  # emp_id -> list of deduction dicts
        for emp in existing_emps:
            deductions = EmployeeDeduction.query.filter(
                EmployeeDeduction.employee_id == emp.id,
                EmployeeDeduction.company_id == company_id,
                EmployeeDeduction.is_active == True,
            ).all()
            emp_deds = []
            for ded in deductions:
                # For date-bounded, check if within range
                if ded.tracking_mode == 'date_bounded' and ded.end_date and ded.end_date < today:
                    continue
                # For declining, check exhausted
                if (
                    ded.tracking_mode == 'declining'
                    and ded.remaining_balance is not None
                    and ded.remaining_balance <= 0
                ):
                    continue
                emp_deds.append(ded)
            active_deductions[emp.id] = emp_deds

        # Create/update employees and payslips
        # PDFs are generated lazily on download (not at approval time)
        from payroll_engine.models import User
        from payroll_engine.payroll_elements import calculate_payroll_from_assignments

        salary_reason = None
        actor = db.session.get(User, user_id)
        for emp_data in employees_data:
            emp = emp_by_eid.get(emp_data['id'])
            basic = salary_amount(emp_data['basic'])
            allowances = salary_amount(emp_data['allowances'])
            old_values, new_values = salary_values(emp, basic, allowances)
            if old_values:
                if actor is None:
                    raise SalaryChangeRefusedError('A user account is required to change salaries.', 403)
                if salary_reason is None:
                    salary_reason = authorize_salary_change(company_id, actor, emp, salary_credentials or {})
                else:
                    check_salary_target(actor, emp)
            has_bank_metadata = '_bank_file_supplied' in emp_data
            file_supplied_bank = bool(emp_data.get('_bank_file_supplied')) if has_bank_metadata else None
            row_bank = str(emp_data.get('bank', '') or '').strip()
            used_file_bank = bool(file_supplied_bank and row_bank) if has_bank_metadata else False
            if not emp:
                try:
                    start_date_val = coerce_start_date(emp_data.get('start_date'))
                except ValueError:
                    start_date_val = None
                emp = Employee(
                    employee_id=emp_data['id'],
                    name=emp_data['name'],
                    basic_salary=basic,
                    allowances=allowances,
                    bank_account=row_bank if used_file_bank else None,
                    bank_or_telebirr=row_bank if (not has_bank_metadata or used_file_bank) else '',
                    tin=emp_data.get('tin') or None,
                    start_date=start_date_val,
                    company_id=company_id,
                )
                db.session.add(emp)
                emp_by_eid[emp_data['id']] = emp
            else:
                emp.basic_salary = basic
                emp.allowances = allowances
                if has_bank_metadata:
                    # Issue #216: only a non-blank value actually supplied by
                    # the uploaded bank_or_telebirr column may update the saved
                    # bank details. A blank cell, an ignored alias, or a
                    # last-payroll row preserves both saved fields exactly as
                    # they are.
                    if used_file_bank:
                        emp.bank_account = row_bank
                        emp.bank_or_telebirr = row_bank
                else:
                    # Legacy hand-built draft rows keep their old behaviour.
                    emp.bank_or_telebirr = emp_data.get('bank', '')
                if emp_data.get('tin'):
                    emp.tin = emp_data['tin']
            if has_bank_metadata and not used_file_bank:
                # Issue #216: a row that did not carry a non-blank file bank
                # value must pay the employee's current saved account,
                # including changes made after the upload was prepared.
                bank_for_payslip = str(emp.bank_account or emp.bank_or_telebirr or '').strip()
            else:
                bank_for_payslip = row_bank
            if old_values:
                stage_salary_change(
                    company_id,
                    actor,
                    emp,
                    salary_reason,
                    old_values,
                    new_values,
                    action='employee_salary_changed',
                    effective_date=run.run_date,
                )
            db.session.flush()

            # --- BUG FIX: Apply leave reductions and deductions ---
            sick_red, unpaid_red = leave_reductions.get(emp.id, (Decimal('0'), Decimal('0')))

            # ---- The bridge (spec: "new assignments if present, else old records")
            #
            # An employee with no pay-item assignments at all has not been
            # backfilled yet. The elements engine can only assemble gross FROM
            # assignments, so calling it blind returns gross=0 / net=0 and
            # silently pays the employee nothing. In that case keep the legacy
            # path (the draft's pre-computed figures) until the backfill
            # migration runs. Once the employee has any active assignment the
            # engine is authoritative.
            has_assignments = (
                PayrollItemAssignment.query.filter_by(company_id=company_id, employee_id=emp.id, is_active=True).first()
                is not None
            )

            # Legacy CSV import: the draft row's `allowances` column was
            # annotated by the upload path. Materialise it as an assignment
            # BEFORE the bridge check, so an imported employee is not silently
            # treated as un-backfilled and dropped to the legacy path.
            if 'general_allowance' in emp_data:
                general_allowance = _ensure_general_allowance(emp, company_id)
                has_assignments = has_assignments or general_allowance is not None

            if has_assignments:
                # Basic salary must be represented as an assignment for gross to
                # include it. Without this an employee carrying only a General
                # Allowance row is paid 2,500 instead of 12,500.
                _ensure_basic_assignment(emp, company_id)

                # Legacy bridge: EmployeeDeduction rows are still honoured. But a
                # row the BACKFILL already converted is now represented by a
                # PayrollItemAssignment, and the engine would apply BOTH -- double
                # deducting the employee. Skip any legacy row whose type already
                # has a backfilled assignment for this employee.
                legacy_deductions = [
                    d for d in active_deductions.get(emp.id, []) if not _deduction_is_backfilled(emp.id, company_id, d)
                ]

                # Units for rate_x_units pay items (lock-in 4). The draft carries
                # whatever the upload/autosave collected; keys are matched against
                # assignment.units_field first, then the item key itself.
                units_input = _build_units_input(emp_data)

                # Overtime entries still come from their own module (spec 2d).
                ot_entries = [
                    {'hours': e.get('hours', 0), 'type': e.get('type', 'day')} for e in (emp_data.get('overtime') or [])
                ]

                # Elements engine: reads the employee's active
                # PayrollItemAssignment rows for the run period. `deductions` is
                # the legacy bridge -- EmployeeDeduction rows are still honoured
                # until the backfill migration moves them, but they are no longer
                # computed by hand here. The engine merges bridge rows with new
                # assignment rows and returns the merged deduction_details.
                calc = calculate_payroll_from_assignments(
                    emp,
                    company_id,
                    today,
                    units_input=units_input,
                    overtime_entries=ot_entries or None,
                    deductions=legacy_deductions or None,
                    sick_leave_reduction=sick_red + unpaid_red,
                )

                deduction_details = calc['deduction_details']
                final_net = calc['net']
                gross = calc['gross']
                tax = calc['tax']
                pension_employee = calc['pension_employee']
                pension_employer = calc['pension_employer']
                line_items = calc.get('line_items')
                exempt_allowances = calc.get('exempt_allowances')
                taxable_income = calc.get('taxable')
                from payroll_engine.services.correction_context import freeze_context

                calculation_context = freeze_context(
                    today,
                    employee_id=emp.employee_id,
                    name=emp_data.get('name') or emp.name,
                    bank=bank_for_payslip,
                    tin=emp_data.get('tin') or '',
                    department=emp.department,
                    position=emp.position,
                )
            else:
                # Legacy path: pre-computed draft figures, with the
                # hand-rolled deduction loop that pre-dates the engine.
                net_before_deductions = Decimal(str(emp_data['net'])) - sick_red - unpaid_red
                deduction_details = []
                total_deductions = Decimal('0')
                for ded in active_deductions.get(emp.id, []):
                    if ded.amount_mode == 'percentage':
                        ded_amount = (net_before_deductions * ded.amount / Decimal('100')).quantize(Decimal('0.01'))
                    else:
                        ded_amount = ded.amount
                    if ded.tracking_mode == 'declining' and ded.remaining_balance is not None:
                        ded_amount = min(ded_amount, ded.remaining_balance)
                    ded_amount = min(ded_amount, net_before_deductions - total_deductions)
                    if ded_amount > 0:
                        total_deductions += ded_amount
                        deduction_details.append(
                            {
                                'id': ded.id,
                                'type': ded.deduction_type,
                                'type_label': ded.type_label,
                                'label': ded.label,
                                'amount': float(ded_amount),
                                'remaining_balance': float(ded.remaining_balance) if ded.remaining_balance else None,
                            }
                        )
                        # Balance mutation belongs to _decline_balances below,
                        # once for both the legacy fallback and bridge paths.
                final_net = net_before_deductions - total_deductions
                gross = Decimal(str(emp_data['gross']))
                tax = Decimal(str(emp_data['tax']))
                pension_employee = Decimal(str(emp_data['pension_employee']))
                pension_employer = Decimal(str(emp_data['pension_employer']))
                line_items = None  # legacy path has no engine breakdown
                exempt_allowances = None
                taxable_income = None
                # Retain only the approved payment identity, not invented tax inputs.
                calculation_context = {
                    'payment_snapshot': {
                        'id': emp_data['id'],
                        'name': emp_data.get('name') or emp.name,
                        'bank': bank_for_payslip,
                        'tin': emp_data.get('tin') or '',
                    }
                }

            _assert_review_matches_calculation(
                emp_data,
                gross,
                tax,
                pension_employee,
                pension_employer,
                final_net.quantize(Decimal('0.01')),
            )

            payslip = Payslip(
                payroll_run_id=run.id,
                employee_id=emp.id,
                company_id=company_id,
                pdf_status='not_generated',  # Lazy: generated on first download
                gross_salary=gross,
                tax=tax,
                employee_pension=pension_employee,
                employer_pension=pension_employer,
                net_pay=final_net.quantize(Decimal('0.01')),
                sick_leave_reduction=sick_red,
                unpaid_leave_reduction=unpaid_red,
                deduction_details=deduction_details,
                line_items=line_items,
                exempt_allowances=exempt_allowances,
                taxable_income=taxable_income,
                calculation_context=calculation_context,
            )
            db.session.add(payslip)

            # Decrement declining-balance balances from the engine's result so
            # the ledger stays in step with what was actually deducted.
            _decline_balances(emp.id, company_id, deduction_details)

        # Freeze the pay-item settings this approval used (catalog PR 4a),
        # in the same transaction as the payslips.
        from payroll_engine.item_snapshot import capture_run_item_snapshot

        capture_run_item_snapshot(run, company_id, today)

        run.status = 'completed'

        # Compliance scoring — Issue #133: real period start/end (period_end = last day of run's month).
        company = db.session.get(Company, company_id)
        period_start, period_end = period_bounds(run.run_date)
        score, _status = compute_compliance_score(
            company=company,
            payroll_date=period_end.isoformat(),
            period_start=period_start,
            period_end=period_end,
            disbursement_date=run.approved_at.date().isoformat() if run.approved_at else None,
        )

        # Audit log
        create_audit_log(
            company_id=company_id,
            user_id=user_id,
            action='payroll_run_completed',
            details={
                'run_id': run.id,
                'employee_count': len(employees_data),
                'compliance_score': score,
                'approved_by': user_email,
                'approval_ip': request_ip,
            },
        )

        # Save in-app notices with the payroll. External delivery must wait
        # until after commit, so a rollback cannot send a false notification.
        from payroll_engine.notifications import create_in_app_notification

        all_payslips = Payslip.query.filter_by(payroll_run_id=run.id, company_id=run.company_id).all()
        for ps in all_payslips:
            emp = ps.employee
            if emp and emp.user_id:
                create_in_app_notification(
                    company_id=company_id,
                    user_id=emp.user_id,
                    message=f'Your payslip for {run.period or "this month"} is ready. Net pay: ETB {ps.net_pay:,.2f}.',
                    notif_type='success',
                    link=f'/my/payslips/{ps.id}',
                )

        # Clean up draft
        PayrollDraft.query.filter_by(payroll_run_id=run.id, company_id=run.company_id).delete()

        # Notify the approver
        create_notification(
            company_id=company_id,
            user_id=user_id,
            message=f'Payroll approved for {len(employees_data)} employees. Payment is still pending.',
            type='success',
            link=f'/payroll/runs/{run.id}',
        )

        # Delivery intent is part of the approval transaction. The route
        # dispatches the single post-commit notification path and the single
        # PDF batch. Employee WhatsApps are never sent from this service, so
        # the legacy service and the approval route cannot both send them.
        run.pdf_pending = True

        # Single commit — all or nothing
        db.session.commit()

        # Fire webhook — payroll completed
        try:
            from payroll_engine.webhooks import fire_webhook

            fire_webhook(
                company_id,
                'payroll.completed',
                {
                    'run_id': run.id,
                    'reference': run.reference,
                    'period': run.period,
                    'employee_count': len(employees_data),
                    'total_gross': float(sum(e.get('gross', 0) for e in employees_data)),
                    'total_tax': float(sum(e.get('tax', 0) for e in employees_data)),
                    'total_net': float(sum(e.get('net', 0) for e in employees_data)),
                    'compliance_score': score,
                },
            )
        except Exception:
            pass

        # Build result message
        message = f'Payroll approved for {len(employees_data)} employees. Payment is still pending. PDFs will be generated on download.'

        return ApprovalResult(
            success=True,
            message=message,
            employee_count=len(employees_data),
            compliance_score=score,
            redirect_to='detail',
        )

    except SalaryChangeRefusedError as refusal:
        record_salary_refusal(company_id, user_id, refusal)
        return ApprovalResult(success=False, message=str(refusal), redirect_to='confirm')
    except ReviewedPayrollMismatchError as error:
        db.session.rollback()
        return ApprovalResult(success=False, message=str(error), redirect_to='detail')
    except Exception as e:
        # Roll back the entire approval attempt
        db.session.rollback()

        # Log the failure in a separate transaction
        try:
            # Rollback restores the review/pending state and the draft. Keep
            # that state so the owner can retry after the failure is resolved.
            create_audit_log(
                company_id=company_id,
                user_id=user_id,
                action='payroll_run_failed',
                details={'run_id': run.id, 'error': str(e)},
            )
            db.session.commit()
        except Exception:
            db.session.rollback()

        return ApprovalResult(
            success=False,
            error=str(e),
            redirect_to='upload',
        )
