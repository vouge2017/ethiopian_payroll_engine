"""Missing-TIN warning, confirmation and audit helpers (issue #132).

The official eTax TIN format is OPEN: Josef or the accountant must confirm the
rule before the product enforces a length or digit pattern. ``tin_format_warning``
is therefore a deliberate no-op hook, not a forgotten check.
"""

import hmac
from hashlib import sha256

TIN_FORMAT_OPEN = True
TIN_AUDIT_ACTION = 'TIN_MISSING_CONFIRMED'

# One canonical sentence for every MISSING_TIN surface. The validation rule,
# the Excel engine, review exceptions and proactive checks all use this text so
# the user never sees two different explanations for the same fact.
MISSING_TIN_REQUIREMENT = (
    'eTax and the Ministry of Revenues require a TIN for every employee row. '
    'Without it the tax report cannot be prepared correctly, and the missing TIN may be reported.'
)
MISSING_TIN_HINT = (
    'Ask the employee for their TIN and update their profile, or explicitly confirm the missing '
    'TIN when approving payroll. The tax report (eTax/ERCA) can still be exported.'
)


def missing_tin_message(name):
    """Canonical warning for one employee without a TIN."""
    return f'{name} has no TIN (Tax Identification Number). {MISSING_TIN_REQUIREMENT}'


def normalize_tin(value):
    """Return a stripped TIN, treating None and whitespace as missing."""
    return str(value or '').strip()


def tin_format_warning(tin):
    """Return a format warning for a TIN, or None while the format is OPEN.

    Do not add a length or digit rule here until the owner confirms the
    official eTax/Ministry of Revenues TIN format.
    """
    return None


def missing_tin_employees(rows):
    """Return the employees in payroll rows whose frozen TIN is blank.

    Each item is ``{'employee_id': ..., 'name': ...}`` so the warning and the
    audit row can name every affected employee rather than only counting them.
    """
    missing = []
    for row in rows or []:
        if not isinstance(row, dict):
            continue
        if normalize_tin(row.get('tin')):
            continue
        employee_id = str(row.get('id') or row.get('employee_id') or '')
        name = str(row.get('name') or employee_id or 'Employee')
        missing.append({'employee_id': employee_id, 'name': name})
    return missing


def missing_tin_fingerprint(employees):
    """Bind a confirmation to the exact set of employees it named."""
    employee_ids = sorted({employee.get('employee_id', '') for employee in employees or []})
    return sha256('|'.join(employee_ids).encode('utf-8')).hexdigest()


def confirmation_matches(form, employees):
    """True only for an explicit checkbox plus the fingerprint shown on screen."""
    if not employees:
        return True
    confirmed = str(form.get('missing_tin_confirmed') or '').strip().lower()
    if confirmed not in ('yes', 'on', 'true', '1'):
        return False
    submitted = str(form.get('missing_tin_fingerprint') or '').strip()
    if not submitted:
        return False
    expected = missing_tin_fingerprint(employees)
    return hmac.compare_digest(submitted.encode('utf-8'), expected.encode('utf-8'))


def frozen_tin(payslip):
    """TIN approved with this payslip, never today's edited employee record.

    Worksheet payslips store it under ``calculation_context.employee.tin``.
    CSV approvals store the same value in the payment snapshot. Legacy payslips
    with no calculation context at all fall back to the live record; a context
    that exists but has no TIN is shown as missing, never filled from today's
    employee record.
    """
    context = getattr(payslip, 'calculation_context', None)
    if isinstance(context, dict):
        employee = context.get('employee') or {}
        if isinstance(employee, dict) and 'tin' in employee:
            return normalize_tin(employee.get('tin'))
        snapshot = context.get('payment_snapshot') or {}
        if isinstance(snapshot, dict) and 'tin' in snapshot:
            return normalize_tin(snapshot.get('tin'))
        # A frozen context without a TIN means history did not retain one.
        # Never substitute today's edited employee record.
        return ''
    employee = getattr(payslip, 'employee', None)
    return normalize_tin(getattr(employee, 'tin', '')) if employee is not None else ''


def missing_tin_export_message(employees, language='en'):
    """One honest export warning that names every affected employee."""
    from payroll_engine.i18n import get_string

    names = ', '.join(f'{employee["name"]} ({employee["employee_id"]})' for employee in employees)
    return (
        f'{len(employees)} employee(s) have no TIN: {names}. {get_string("missing_tin_export_warning_body", language)}'
    )


def missing_tin_payslips(payslips):
    """Approved payslips whose frozen TIN is blank, with employee identity."""
    missing = []
    for payslip in payslips or []:
        if frozen_tin(payslip):
            continue
        employee = getattr(payslip, 'employee', None)
        missing.append(
            {
                'employee_id': str(getattr(employee, 'employee_id', '') or ''),
                'name': str(getattr(employee, 'name', '') or 'Employee'),
            }
        )
    return missing


def record_missing_tin_bypass(
    *,
    run,
    company_id,
    user_id,
    user_email,
    actor_role,
    employees,
    request_ip=None,
    authorized_for=None,
):
    """Write the one audit row for a confirmed missing-TIN bypass.

    The caller must add this in the same transaction as the payroll effects so
    a failed approval cannot leave an audit row claiming a bypass happened.
    """
    from payroll_engine.shared import create_audit_log

    employee_rows = list(employees)
    run_date = getattr(run, 'run_date', None)
    details = {
        'company_id': company_id,
        'run_id': run.id,
        'reference': run.reference,
        'period': run_date.isoformat() if run_date else None,
        'employees': employee_rows,
        'employee_ids': [employee.get('employee_id') for employee in employee_rows],
        'employee_count': len(employee_rows),
        'accepted': True,
        'role': actor_role,
        'approver_user_id': user_id,
        'approver_email': user_email,
        'approval_ip': request_ip,
    }
    if authorized_for:
        details['authorized_for'] = authorized_for
    return create_audit_log(
        company_id=company_id,
        user_id=user_id,
        action=TIN_AUDIT_ACTION,
        details=details,
    )
