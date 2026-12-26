"""Shared future-hire eligibility rule (issue #191).

An employee whose employment start date is after the last day of a run's pay
period is not paid in that run.  Employees with no start date keep the existing
behaviour (eligible), and dates on or before the period end are eligible too.
"""

import calendar
from datetime import date, datetime


def month_end(day):
    """Last calendar day of the month containing ``day``."""
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def run_period_end(run):
    """Pay-period end already used by the run/approval path.

    Worksheet runs calculate and approve at the end of the selected month;
    other runs calculate at their ``run_date`` (falling back to today).
    """
    run_date = getattr(run, 'run_date', None) or date.today()
    if getattr(run, 'source', None) == 'spreadsheet':
        return month_end(run_date)
    return run_date


def coerce_start_date(value):
    """Return a date, or None when no start date was supplied.

    ISO date strings (and date/datetime values from Excel) are accepted.
    Raises ValueError for text that cannot be interpreted as a date.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        try:
            return datetime.fromisoformat(text).date()
        except ValueError as exc:
            raise ValueError(f'Invalid start date: {value!r}') from exc


def is_eligible(start_date, period_end):
    """True when the employee is on payroll by the end of the pay period."""
    parsed = coerce_start_date(start_date)
    return parsed is None or parsed <= period_end


def _person_label(employee_id, name):
    name = str(name or '').strip()
    employee_id = str(employee_id or '').strip()
    if name and employee_id and name != employee_id:
        return f'{name} ({employee_id})'
    return name or employee_id or 'Employee'


def _start_text(value):
    try:
        parsed = coerce_start_date(value)
    except ValueError:
        return str(value).strip()
    return parsed.isoformat() if parsed is not None else ''


def exclusion_reason(employee_id, name, start_date, period_end):
    return (
        f'{_person_label(employee_id, name)} starts {_start_text(start_date)}, '
        f'after the pay period ends {period_end.isoformat()}.'
    )


def excluded_entry(employee_id, name, start_date, period_end, *, reason=None):
    return {
        'employee_id': str(employee_id or '').strip(),
        'name': str(name or '').strip(),
        'start_date': _start_text(start_date) or None,
        'period_end': period_end.isoformat(),
        'reason': reason or exclusion_reason(employee_id, name, start_date, period_end),
    }


def no_eligible_message(excluded):
    """Clear explanation naming every person left out and why."""
    reasons = ' '.join(entry['reason'] for entry in excluded)
    return f'No employee is eligible for this payroll period. {reasons} No payroll run was saved.'.strip()


def partition_employees(employees, period_end):
    """Split saved Employee records into eligible employees and excluded entries."""
    eligible = []
    excluded = []
    for employee in employees:
        try:
            start_date = coerce_start_date(employee.start_date)
        except ValueError:
            excluded.append(
                excluded_entry(
                    employee.employee_id,
                    employee.name,
                    employee.start_date,
                    period_end,
                    reason=(
                        f'{_person_label(employee.employee_id, employee.name)} has an invalid start date '
                        f'{employee.start_date!r}; eligibility for the pay period ending '
                        f'{period_end.isoformat()} cannot be checked.'
                    ),
                )
            )
            continue
        if start_date is not None and start_date > period_end:
            excluded.append(excluded_entry(employee.employee_id, employee.name, start_date, period_end))
        else:
            eligible.append(employee)
    return eligible, excluded


def _saved_by_employee_id(saved_employees, company_id, employee_ids):
    if saved_employees is not None:
        if isinstance(saved_employees, dict):
            return {str(code): employee for code, employee in saved_employees.items()}
        return {str(employee.employee_id): employee for employee in saved_employees}
    if company_id is None or not employee_ids:
        return {}
    from payroll_engine.models import Employee

    employees = Employee.query.filter(
        Employee.company_id == company_id,
        Employee.is_deleted.is_(False),
        Employee.employee_id.in_(sorted(employee_ids)),
    ).all()
    return {str(employee.employee_id): employee for employee in employees}


def partition_rows(rows, company_id, period_end, *, id_key='id', name_key='name', start_key='start_date'):
    """Split calculated/payroll rows using saved employees and any row start date.

    The saved Employee record is matched by employee ID and every start date on
    the row/file is checked as well.  The later date decides eligibility so that
    either source can exclude a future hire.
    """
    rows = list(rows or [])
    employee_ids = {str(row.get(id_key) or row.get('employee_id') or row.get('id') or '').strip() for row in rows} - {
        ''
    }
    saved = _saved_by_employee_id(None, company_id, employee_ids)
    return _partition_rows_with_saved(rows, saved, period_end, id_key=id_key, name_key=name_key, start_key=start_key)


def partition_rows_for_saved(
    rows, saved_employees, period_end, *, id_key='id', name_key='name', start_key='start_date'
):
    """Same as ``partition_rows`` when saved employees were already fetched."""
    saved = _saved_by_employee_id(saved_employees, None, set())
    return _partition_rows_with_saved(
        list(rows or []), saved, period_end, id_key=id_key, name_key=name_key, start_key=start_key
    )


def _partition_rows_with_saved(rows, saved_by_id, period_end, *, id_key, name_key, start_key):
    eligible = []
    excluded = []
    for row in rows:
        employee_id = str(row.get(id_key) or row.get('employee_id') or row.get('id') or '').strip()
        employee = saved_by_id.get(employee_id)
        name = row.get(name_key) or row.get('name') or (employee.name if employee else '')
        row_start_raw = row.get(start_key) if isinstance(row, dict) else None
        try:
            row_start = coerce_start_date(row_start_raw)
        except ValueError:
            excluded.append(
                excluded_entry(
                    employee_id,
                    name,
                    row_start_raw,
                    period_end,
                    reason=(
                        f'{_person_label(employee_id, name)} has an invalid start date {row_start_raw!r}; '
                        f'eligibility for the pay period ending {period_end.isoformat()} cannot be checked.'
                    ),
                )
            )
            continue
        saved_start = None
        if employee is not None:
            try:
                saved_start = coerce_start_date(employee.start_date)
            except ValueError:
                saved_start = None
        after_dates = [value for value in (saved_start, row_start) if value is not None and value > period_end]
        if after_dates:
            # Report the latest date that made the row ineligible.
            excluded.append(excluded_entry(employee_id, name, max(after_dates), period_end))
        else:
            eligible.append(row)
    return eligible, excluded
