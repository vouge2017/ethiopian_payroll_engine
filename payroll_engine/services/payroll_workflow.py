"""Payroll workflow service — orchestrates CSV parsing, validation, and draft creation.

Routes in main.py delegate to this module so they stay thin.
"""

import math
import os
from datetime import date, datetime

from payroll_engine.payroll import calculate_payroll
from payroll_engine.tax import calculate_tax_breakdown


def _template_comment_or_blank(line: str) -> bool:
    """True for lines shipped by the CSV template that carry no data.

    Handles blank lines, '#' comments, and quoted comments like
    '"# supported banks: cbe, dashen, awash, telebirr"'.
    """
    s = line.strip()
    if not s:
        return True
    if s.startswith('"'):
        s = s.lstrip('"').lstrip().rstrip('"')
    return s.startswith('#')


def _is_comment_or_blank_row(line: str, required_col_count: int = 4) -> bool:
    """True for comment or blank lines after headers, but False for data rows starting with '#'.

    Data rows with an employee ID starting with '#' (e.g. '#EMP001' or '"#EMP001"')
    have multiple columns matching the CSV table schema. Genuine comments have fewer
    columns than the required schema.
    """
    s = line.strip()
    if not s:
        return True
    if not (s.startswith('#') or (s.startswith('"') and s.lstrip('"').lstrip().startswith('#'))):
        return False
    try:
        import csv as _csv

        row = next(_csv.reader([line]))
        return len(row) < required_col_count
    except Exception:
        return True


def parse_and_calculate_payroll(
    filepath: str, *, company_id=None, warnings: list[str] | None = None
) -> tuple[list[dict], list[str]]:
    """Parse a CSV or Excel file and calculate payroll for each row.

    Returns:
        (employees_data, row_errors) where employees_data is a list of dicts
        with calculated payroll fields, and row_errors is a list of error strings.

    When ``company_id`` is supplied, an unreadable ``start_date`` for an
    existing saved employee is ignored in favour of the saved start date and
    reported through the optional non-blocking ``warnings`` collector.  An
    unreadable date for a new/unknown employee stays a blocking row error and
    asks for ``YYYY-MM-DD`` instead of guessing day/month order.
    """
    from payroll_engine.services.start_date_eligibility import coerce_start_date

    employees_data = []
    row_errors = []
    if warnings is None:
        warnings = []

    # Detect file type
    ext = os.path.splitext(filepath)[1].lower()
    is_excel = ext in ('.xlsx', '.xls')

    if is_excel:
        from payroll_engine.excel_import import parse_salary, read_xlsx

        rows = read_xlsx(filepath)
        if not rows:
            raise ValueError('Excel file is empty or has no data')
        required = ['employee_id', 'name', 'basic_salary', 'allowances']
        available = set(rows[0].keys()) if rows else set()
        missing = [col for col in required if col not in available]
        if missing:
            raise ValueError(f'Missing required columns: {", ".join(missing)}')
        reader_iter = enumerate(rows, start=2)
    else:
        import csv as csv_module

        # utf-8-sig: the shipped template and Excel round-trips carry a BOM;
        # plain utf-8 would leave \ufeff fused into the first header key.
        f_handle = open(filepath, newline='', encoding='utf-8-sig')
        # Skip leading template comments and blank lines before the header row,
        # but preserve data rows whose employee_id begins with '#'.
        required = ['employee_id', 'name', 'basic_salary', 'allowances']
        csv_lines = []
        header_found = False
        for line in f_handle:
            if not header_found:
                if _template_comment_or_blank(line):
                    continue
                header_found = True
                csv_lines.append(line)
            else:
                if _is_comment_or_blank_row(line, len(required)):
                    continue
                csv_lines.append(line)

        reader = csv_module.DictReader(csv_lines)
        if not reader.fieldnames:
            f_handle.close()
            raise ValueError('CSV file is empty or has no headers')
        missing = [col for col in required if col not in reader.fieldnames]
        if missing:
            f_handle.close()
            raise ValueError(f'Missing required columns: {", ".join(missing)}')
        reader_iter = enumerate(reader, start=2)

    try:
        for row_idx, row in reader_iter:
            try:
                if is_excel:
                    basic_raw = row.get('basic_salary', 0) or 0
                    allow_raw = row.get('allowances', 0) or 0
                    basic = float(parse_salary(basic_raw))
                    allow = float(parse_salary(allow_raw))
                else:
                    basic_raw = row.get('basic_salary', '0') or '0'
                    allow_raw = row.get('allowances', '0') or '0'
                    basic = float(basic_raw)
                    allow = float(allow_raw)
                if not (math.isfinite(basic) and math.isfinite(allow)):
                    raise ValueError('NaN or Infinity')
            except (ValueError, TypeError):
                row_errors.append(
                    f'Row {row_idx}: invalid numeric value '
                    f"(basic_salary='{row.get('basic_salary', '')}', "
                    f"allowances='{row.get('allowances', '')}')"
                )
                continue
            result = calculate_payroll(basic, allow)
            tax_bd = calculate_tax_breakdown(result['taxable'])
            employee_code = str(row.get('employee_id', '')).strip()
            raw_start_date = row.get('start_date')
            if isinstance(raw_start_date, datetime):
                start_date_value = raw_start_date.date().isoformat()
            elif isinstance(raw_start_date, date):
                start_date_value = raw_start_date.isoformat()
            else:
                start_date_text = str(raw_start_date or '').strip()
                if not start_date_text:
                    start_date_value = ''
                else:
                    try:
                        parsed_start = coerce_start_date(start_date_text)
                    except ValueError:
                        saved_employee = None
                        if company_id is not None and employee_code:
                            from payroll_engine.models import Employee

                            saved_employee = Employee.query.filter_by(
                                company_id=company_id,
                                employee_id=employee_code,
                                is_deleted=False,
                            ).first()
                        if saved_employee is None:
                            row_errors.append(
                                f'Row {row_idx}: unreadable start_date {start_date_text!r} for '
                                f'{employee_code or "employee"}; use YYYY-MM-DD (for example 2024-01-15).'
                            )
                            continue
                        try:
                            saved_start = coerce_start_date(saved_employee.start_date)
                        except ValueError:
                            saved_start = None
                        start_date_value = saved_start.isoformat() if saved_start is not None else ''
                        warnings.append(
                            f'Row {row_idx}: unreadable start_date {start_date_text!r} for '
                            f'{employee_code} was ignored; the saved employee start date '
                            f'{start_date_value or "(blank)"} was used instead. '
                            'Use YYYY-MM-DD for dates in the file.'
                        )
                    else:
                        start_date_value = parsed_start.isoformat() if parsed_start is not None else ''
            employees_data.append(
                {
                    'id': employee_code,
                    'name': str(row.get('name', '')).strip(),
                    'phone': str(row.get('phone', '')).strip(),
                    'department': str(row.get('department', '')).strip(),
                    'position': str(row.get('position', '')).strip(),
                    'start_date': start_date_value,
                    'basic': basic,
                    'allowances': allow,
                    'gross': result['gross'],
                    'taxable': result['taxable'],
                    'tax': result['tax'],
                    'pension_employee': result['pension_employee'],
                    'pension_employer': result['pension_employer'],
                    'net': result['net'],
                    'bank_account': str(row.get('bank_account', '')).strip(),
                    'bank': str(row.get('bank_or_telebirr', '')).strip(),
                    'tin': str(row.get('tin', '')).strip(),
                    'fayda_fin': str(row.get('fayda_fin', '')).strip(),
                    'tax_breakdown': tax_bd,
                }
            )
    finally:
        if not is_excel:
            f_handle.close()

    return employees_data, row_errors


def approved_leave_reasons(company_id: int, employee_codes, for_date=None) -> dict[str, set[str]]:
    """Return ``employee_code -> {approved sick/unpaid leave facts}`` in the pay month.

    Both CSV upload review and approval of an already-uploaded run use this so
    sick and unpaid leave get the same treatment and the same wording.
    """
    codes = {str(code).strip() for code in employee_codes if str(code).strip()}
    if not codes:
        return {}

    from payroll_engine.leave import LeaveType
    from payroll_engine.models import Employee, Leave
    from payroll_engine.services.start_date_eligibility import month_end

    payroll_date = for_date or date.today()
    month_start = payroll_date.replace(day=1)
    pay_month_end = month_end(payroll_date)
    employees = Employee.query.filter(
        Employee.company_id == company_id,
        Employee.employee_id.in_(codes),
        Employee.is_deleted.is_(False),
    ).all()
    if not employees:
        return {}
    employees_by_id = {employee.id: employee for employee in employees}
    facts_by_type = {LeaveType.SICK: 'approved sick leave', LeaveType.UNPAID: 'approved unpaid leave'}
    leaves = Leave.query.filter(
        Leave.company_id == company_id,
        Leave.employee_id.in_(employees_by_id),
        Leave.leave_type.in_(list(facts_by_type)),
        Leave.status == 'approved',
        Leave.start_date <= pay_month_end,
        Leave.end_date >= month_start,
    ).all()
    reasons: dict[str, set[str]] = {}
    for leave in leaves:
        if max(leave.start_date, month_start) <= min(leave.end_date, pay_month_end):
            code = employees_by_id[leave.employee_id].employee_id
            reasons.setdefault(code, set()).add(facts_by_type[leave.leave_type])
    return reasons


def worksheet_fact_reasons(company_id: int, employee_codes, for_date=None) -> dict[str, set[str]]:
    """Return ``employee_code -> {monthly-worksheet facts}`` for the pay month.

    'Use Last Payroll' (and any simple review) cannot include facts the
    monthly worksheet owns: a saved worksheet bonus, saved absence days
    (paid as additional unpaid days), or overtime entries dated inside the
    pay month. Zero values never count — only facts that would change pay.
    Preview, validate and approval all use this so the same facts get the
    same treatment and wording everywhere.
    """
    codes = {str(code).strip() for code in employee_codes if str(code).strip()}
    if not codes:
        return {}

    from payroll_engine.models import Employee, OvertimeEntry, SpreadsheetInput
    from payroll_engine.services.start_date_eligibility import month_end

    payroll_date = for_date or date.today()
    month_start = payroll_date.replace(day=1)
    pay_month_end = month_end(payroll_date)
    employees = Employee.query.filter(
        Employee.company_id == company_id,
        Employee.employee_id.in_(codes),
        Employee.is_deleted.is_(False),
    ).all()
    if not employees:
        return {}
    employees_by_id = {employee.id: employee for employee in employees}

    reasons: dict[str, set[str]] = {}
    saved_inputs = SpreadsheetInput.query.filter(
        SpreadsheetInput.company_id == company_id,
        SpreadsheetInput.employee_id.in_(employees_by_id),
        SpreadsheetInput.period_start == month_start,
    ).all()
    for saved in saved_inputs:
        employee = employees_by_id.get(saved.employee_id)
        if employee is None:
            continue
        if (saved.bonus or 0) > 0:
            reasons.setdefault(employee.employee_id, set()).add('a saved worksheet bonus')
        if (saved.absence_days or 0) > 0:
            reasons.setdefault(employee.employee_id, set()).add('saved worksheet absence days (additional unpaid days)')

    overtime_entries = OvertimeEntry.query.filter(
        OvertimeEntry.company_id == company_id,
        OvertimeEntry.employee_id.in_(employees_by_id),
        OvertimeEntry.date >= month_start,
        OvertimeEntry.date <= pay_month_end,
    ).all()
    for entry in overtime_entries:
        employee = employees_by_id.get(entry.employee_id)
        if employee is not None and (entry.hours or 0) > 0:
            reasons.setdefault(employee.employee_id, set()).add('overtime entered for this month')
    return reasons


def csv_review_unsupported_reason(company_id: int, employees_data: list[dict], for_date=None) -> str | None:
    """Explain when the simple CSV review cannot include existing payroll facts."""
    if not employees_data:
        return None

    from sqlalchemy import or_

    from payroll_engine.models import Employee, EmployeeDeduction
    from payroll_engine.models_payroll_elements import (
        PayItemClassification,
        PayItemType,
        PayrollItemAssignment,
    )

    payroll_date = for_date or date.today()
    employee_codes = {str(row.get('id', '')).strip() for row in employees_data}
    employees = Employee.query.filter(
        Employee.company_id == company_id,
        Employee.employee_id.in_(employee_codes),
        Employee.is_deleted.is_(False),
    ).all()
    employees_by_id = {employee.id: employee for employee in employees}
    if not employees_by_id:
        return None

    unsupported: dict[int, set[str]] = {}
    employee_ids = set(employees_by_id)
    legacy_deductions = EmployeeDeduction.query.filter(
        EmployeeDeduction.company_id == company_id,
        EmployeeDeduction.employee_id.in_(employee_ids),
        EmployeeDeduction.is_active.is_(True),
    ).all()
    for deduction in legacy_deductions:
        if deduction.tracking_mode == 'date_bounded' and deduction.end_date and deduction.end_date < payroll_date:
            continue
        if (
            deduction.tracking_mode == 'declining'
            and deduction.remaining_balance is not None
            and deduction.remaining_balance <= 0
        ):
            continue
        unsupported.setdefault(deduction.employee_id, set()).add('active deductions')

    assignment_deductions = (
        PayrollItemAssignment.query.join(PayItemType, PayrollItemAssignment.pay_item_type_id == PayItemType.id)
        .filter(
            PayrollItemAssignment.company_id == company_id,
            PayrollItemAssignment.employee_id.in_(employee_ids),
            PayrollItemAssignment.is_active.is_(True),
            PayItemType.classification == PayItemClassification.DEDUCTION,
            or_(
                PayrollItemAssignment.effective_date.is_(None),
                PayrollItemAssignment.effective_date <= payroll_date,
            ),
            or_(PayrollItemAssignment.end_date.is_(None), PayrollItemAssignment.end_date >= payroll_date),
        )
        .all()
    )
    for assignment in assignment_deductions:
        if (
            assignment.tracking_mode == 'declining'
            and assignment.remaining_balance is not None
            and (assignment.remaining_balance <= 0)
        ):
            continue
        unsupported.setdefault(assignment.employee_id, set()).add('active deductions')

    for code, facts in approved_leave_reasons(company_id, employee_codes, payroll_date).items():
        employee = next(row for row in employees if row.employee_id == code)
        unsupported.setdefault(employee.id, set()).update(facts)

    if not unsupported:
        return None
    employee = min((employees_by_id[employee_id] for employee_id in unsupported), key=lambda row: row.employee_id)
    facts = ' and '.join(sorted(unsupported[employee.id]))
    return (
        f'CSV payroll review does not include {facts} for {employee.employee_id}. '
        'Use the monthly worksheet review instead; no CSV payroll draft was created.'
    )


def check_csv_row_limit(employees_data: list, max_rows: int = 5000) -> str | None:
    """Return an error message if row limit is exceeded, else None."""
    if len(employees_data) > max_rows:
        return f'CSV contains {len(employees_data)} employees — maximum allowed is {max_rows}.'
    return None


def build_period_string(ref_date=None) -> str:
    """Build an Ethiopian period string 'YYYY-MM' from a Gregorian date."""
    from payroll_engine.ethiopian_calendar import gregorian_to_ethiopian

    ref_date = ref_date or date.today()
    eth_year, eth_month, _ = gregorian_to_ethiopian(ref_date)
    return f'{eth_year}-{eth_month:02d}'


def get_previous_payslips(company_id: int):
    """Fetch previous month's payslip data for salary comparison."""
    from payroll_engine.models import PayrollRun

    previous_payslips = {}
    last_run = (
        PayrollRun.query.filter_by(company_id=company_id, status='completed')
        .order_by(PayrollRun.run_date.desc())
        .first()
    )
    if last_run:
        for p in last_run.payslips:
            emp = p.employee
            previous_payslips[emp.employee_id] = {
                'basic': emp.basic_salary,
                'allowances': emp.allowances,
            }
    return previous_payslips


def check_duplicate_period(company_id: int, period: str) -> tuple[str, str] | None:
    """Check if a payroll run already exists for this period.

    Returns (status_message, redirect) tuple or None if no conflict.
    """
    from payroll_engine.ethiopian_calendar import get_ethiopian_month_name
    from payroll_engine.models import PayrollRun

    existing = (
        PayrollRun.query.filter_by(company_id=company_id, period=period)
        .filter(PayrollRun.status.notin_(['failed', 'rejected']))
        .first()
    )
    if existing:
        eth_parts = period.split('-')
        month_name = get_ethiopian_month_name(int(eth_parts[1]), 'en')
        if existing.status == 'locked':
            return (
                f'{month_name} {eth_parts[0]} is locked (#{existing.reference}). Ask the owner to unlock it first.',
                'locked',
            )
        return (
            f'A payroll run for {month_name} {eth_parts[0]} already exists '
            f'(#{existing.reference}, status: {existing.status}). '
            f'Delete or reject it first to reprocess.',
            'duplicate',
        )
    return None


def create_payroll_run(company_id: int, employees_data: list, validation_results: list) -> dict:
    """Create a complete payroll run with draft and validation results.

    Wraps all DB writes in a transaction so a partial failure rolls back cleanly.

    Returns dict with keys: run_id, employees_data, totals.
    """
    from payroll_engine import db
    from payroll_engine.models import PayrollDraft, PayrollRun, PayrollValidationResult
    from payroll_engine.services.start_date_eligibility import month_end, no_eligible_message, partition_rows

    employees_data, excluded = partition_rows(employees_data, company_id, month_end(date.today()))
    if not employees_data:
        raise ValueError(no_eligible_message(excluded))

    try:
        run = PayrollRun(
            company_id=company_id,
            run_date=date.today(),
            status='review',
        )
        run.generate_period()
        db.session.add(run)
        db.session.flush()
        run.generate_reference()

        for vr in validation_results:
            db_vr = PayrollValidationResult(
                payroll_run_id=run.id,
                rule_code=vr.rule_code,
                severity=vr.severity,
                message=vr.message,
                details_json=vr.details,
            )
            db.session.add(db_vr)

        draft = PayrollDraft(
            payroll_run_id=run.id,
            company_id=company_id,
            employee_data=employees_data,
        )
        db.session.add(draft)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    total_gross = sum(e['gross'] for e in employees_data)
    total_tax = sum(e['tax'] for e in employees_data)
    total_net = sum(e['net'] for e in employees_data)

    return {
        'run_id': run.id,
        'employees_data': employees_data,
        'excluded_employees': excluded,
        'validation_results': validation_results,
        'total_gross': total_gross,
        'total_tax': total_tax,
        'total_net': total_net,
    }
