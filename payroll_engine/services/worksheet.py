"""Validate and persist allowed-month worksheet inputs, without approval effects."""

from datetime import date
from decimal import Decimal, InvalidOperation

from flask import abort

from payroll_engine import db
from payroll_engine.models import Employee, SpreadsheetInput
from payroll_engine.shared import create_audit_log

OT_FIELDS = ('ot_day', 'ot_night', 'ot_holiday', 'ot_rest')
MAX_PAST_MONTHS = 11


def _shift_month(first_of_month: date, months: int) -> date:
    """Return the first day of the month shifted by ``months``."""
    month_index = first_of_month.year * 12 + (first_of_month.month - 1) + months
    year, month_zero = divmod(month_index, 12)
    return date(year, month_zero + 1, 1)


def parse_period_start(raw_value, *, today: date | None = None) -> date:
    """Validate a worksheet ``period_start`` string.

    Only the first day of a month in canonical ``YYYY-MM-01`` format is
    accepted, from 11 months before the current month up to the current month
    (inclusive). Future months, older months, and mid-month dates raise
    ``ValueError``.
    """
    if not isinstance(raw_value, str):
        raise ValueError('Select a valid payroll month (YYYY-MM-01). No changes were saved.')
    cleaned = raw_value.strip()
    if not cleaned:
        raise ValueError('Select a valid payroll month (YYYY-MM-01). No changes were saved.')
    try:
        period_start = date.fromisoformat(cleaned)
    except ValueError as err:
        raise ValueError('Select a valid payroll month (YYYY-MM-01). No changes were saved.') from err
    if period_start.isoformat() != cleaned:
        raise ValueError('Select a valid payroll month (YYYY-MM-01). No changes were saved.')
    current_month = (today or date.today()).replace(day=1)
    earliest_month = _shift_month(current_month, -MAX_PAST_MONTHS)
    if period_start.day != 1:
        raise ValueError(
            f'Payroll period must be the first day of a month (for example, {period_start.replace(day=1).isoformat()}). '
            'No changes were saved.'
        )
    if period_start > current_month:
        raise ValueError(
            f'Future payroll months are not allowed (latest allowed is {current_month.isoformat()}). '
            'No changes were saved.'
        )
    if period_start < earliest_month:
        raise ValueError(
            f'Payroll month {period_start.isoformat()} is too old. '
            f'You can edit months from {earliest_month.isoformat()} through {current_month.isoformat()}. '
            'No changes were saved.'
        )
    return period_start


def parse_changes(form, company_id, *, today: date | None = None):
    period_start = parse_period_start(form.get('period_start'), today=today)
    try:
        ids = [int(value) for value in form.getlist('emp_id')]
    except ValueError:
        abort(404)
    if any(value <= 0 or value > 2147483647 for value in ids):
        abort(404)
    if not ids or len(ids) != len(set(ids)):
        raise ValueError('Select each employee once before saving.')
    # A stable employee lock serializes writes, including the first insertion.
    employees = (
        Employee.query.filter(Employee.company_id == company_id, Employee.id.in_(ids), Employee.is_deleted.is_(False))
        .order_by(Employee.id)
        .with_for_update()
        .all()
    )
    if len(employees) != len(ids):
        abort(404)
    changes = []
    for employee in employees:
        values = {'emp_id': employee.id, 'employee': employee}
        for field in (*OT_FIELDS, 'absences', 'advance', 'bonus'):
            raw = form.get(f'emp_{employee.id}_{field}', '0').strip() or '0'
            label = {'absences': 'Additional unpaid days', 'bonus': 'Bonus', 'advance': 'Advance'}.get(field, field)
            try:
                value = Decimal(raw)
                valid = value.is_finite() and value >= 0
                if field == 'absences':
                    valid = valid and value <= 30 and value == value.to_integral_value()
                elif field in OT_FIELDS:
                    valid = valid and value <= 200 and value % Decimal('0.5') == 0
                else:
                    valid = valid and value <= Decimal('9999999999.99') and value == value.quantize(Decimal('0.01'))
            except (InvalidOperation, ValueError):
                valid = False
            if not valid:
                rule = (
                    'a whole number from 0 to 30'
                    if field == 'absences'
                    else (
                        'hours from 0 to 200 in half-hour steps'
                        if field in OT_FIELDS
                        else 'a non-negative amount with at most two decimal places'
                    )
                )
                raise ValueError(f'{employee.employee_id}: {label} must be {rule}. No changes were saved.')
            values[field] = value
        if employee.employee_type == 'daily' and (values['bonus'] or values['absences']):
            raise ValueError(
                f'{employee.employee_id}: Additional unpaid days and bonus are currently supported for monthly employees only. No changes were saved.'
            )
        changes.append(values)
    return period_start, changes


def list_invalid_advance_assignments(company_id):
    """Read-only list of advance rows whose effective_date is after end_date.

    These rows were written by the old worksheet advance writer for past
    months. They are invalid in every month, must not be shown, prefilled or
    altered, and are listed here so an operator can reconcile them manually.
    No rows are changed, deactivated or deleted by this query.
    """
    from payroll_engine.models_payroll_elements import PayItemType, PayrollItemAssignment

    rows = (
        PayrollItemAssignment.query.join(PayItemType, PayrollItemAssignment.pay_item_type_id == PayItemType.id)
        .filter(
            PayrollItemAssignment.company_id == company_id,
            PayItemType.company_id == company_id,
            PayItemType.key == 'advance',
            PayrollItemAssignment.effective_date.isnot(None),
            PayrollItemAssignment.end_date.isnot(None),
            PayrollItemAssignment.effective_date > PayrollItemAssignment.end_date,
        )
        .order_by(PayrollItemAssignment.id)
        .all()
    )
    employee_ids = {row.employee_id for row in rows}
    employees = (
        {
            employee.id: employee
            for employee in Employee.query.filter(
                Employee.company_id == company_id,
                Employee.id.in_(employee_ids),
            ).all()
        }
        if employee_ids
        else {}
    )
    return [
        {
            'id': row.id,
            'company_id': row.company_id,
            'employee_id': row.employee_id,
            'employee_code': employees[row.employee_id].employee_id if row.employee_id in employees else None,
            'employee_name': employees[row.employee_id].name if row.employee_id in employees else None,
            'pay_item_type_id': row.pay_item_type_id,
            'fixed_amount': row.fixed_amount,
            'effective_date': row.effective_date,
            'end_date': row.end_date,
            'is_active': row.is_active,
        }
        for row in rows
    ]


def save_inputs(company_id, user_id, period_start, change):
    row = SpreadsheetInput.query.filter_by(
        company_id=company_id, employee_id=change['emp_id'], period_start=period_start
    ).first()
    before = {'bonus': str(row.bonus if row else Decimal('0')), 'absence_days': row.absence_days if row else 0}
    bonus, days = change['bonus'], int(change['absences'])
    if Decimal(before['bonus']) == bonus and before['absence_days'] == days:
        return
    if row is None:
        row = SpreadsheetInput(company_id=company_id, employee_id=change['emp_id'], period_start=period_start)
        db.session.add(row)
    row.bonus = bonus
    row.absence_days = days
    create_audit_log(
        company_id,
        user_id,
        'payroll.worksheet_inputs_saved',
        {
            'employee_id': change['emp_id'],
            'period_start': period_start.isoformat(),
            'previous': before,
            'new': {'bonus': str(bonus), 'absence_days': days},
        },
    )
