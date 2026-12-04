"""Quick Start wizard blueprint — import employees from pasted data."""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import Blueprint, jsonify, render_template, request, url_for
from flask_login import current_user, login_required

from payroll_engine import db, limiter
from payroll_engine.models import Company, Employee
from payroll_engine.services.salary_changes import (
    SALARY_REASONS,
    SalaryChangeRefusedError,
    authorize_salary_change,
    record_salary_refusal,
    salary_amount,
    salary_values,
    stage_salary_change,
)
from payroll_engine.shared import _company_id, role_required

wizard_bp = Blueprint('wizard', __name__)

# Keep the response usable when a pasted file has hundreds of bad rows.
MAX_ROW_ERRORS = 200


def _row_error(row, column, message):
    return {'row': row, 'column': column, 'message': message}


def _format_row_error(error):
    return f'Row {error["row"]}, {error["column"]}: {error["message"]}'


def _error_payload(errors, message, *, skipped=0):
    """Build a 422 body with every row error, capped at MAX_ROW_ERRORS."""
    total = len(errors)
    shown = errors[:MAX_ROW_ERRORS]
    omitted = total - len(shown)
    note = None
    if omitted:
        note = f'{omitted} more row error(s) not shown. Fix the first {len(shown)} and try again.'
        message = f'{message} {omitted} more row error(s) are not shown.'
    return {
        'status': 'error',
        'message': message,
        'imported': 0,
        'skipped': skipped,
        'total_basic_salary': '0.00',
        'errors': [_format_row_error(error) for error in shown],
        'total_errors': total,
        'row_errors': shown,
        'errors_truncated': bool(omitted),
        'errors_omitted': omitted,
        'errors_note': note,
        'warnings': [],
        'total_warnings': 0,
    }


def _validate_row(index, emp_data):
    """Return (row, None) for a good row, or (None, row_error)."""
    row_number = index + 1
    if not isinstance(emp_data, dict):
        return None, _row_error(
            row_number,
            'row',
            'Each employee must be a JSON object. Fix the row and try again.',
        )

    name_raw = emp_data.get('name')
    if not isinstance(name_raw, str) or not name_raw.strip():
        return None, _row_error(row_number, 'name', "Name is required. Enter the employee's full name.")
    name = name_raw.strip()

    phone_raw = emp_data.get('phone')
    if phone_raw is None:
        phone_raw = ''
    elif not isinstance(phone_raw, str):
        phone_raw = str(phone_raw)
    phone_raw = phone_raw.strip()

    # Validate phone if provided. Accept the 10-digit form people paste from
    # phones (e.g. 0911234567) by stripping the leading 0 first. An unfixable
    # phone must not block the row: save the employee without a phone and warn.
    phone = None
    phone_error_msg = None
    if phone_raw:
        from payroll_engine.models import validate_ethiopian_phone

        candidate = phone_raw[1:] if phone_raw.startswith('0') else phone_raw
        is_valid, normalized_phone, phone_error = validate_ethiopian_phone(candidate)
        if is_valid:
            phone = normalized_phone
        else:
            phone_error_msg = phone_error

    salary_raw = emp_data.get('salary', 0)
    try:
        salary = Decimal(str(salary_raw))
    except (InvalidOperation, ValueError):
        return None, _row_error(
            row_number,
            'salary',
            f'"{salary_raw}" is not a number. Enter digits only, like 12000.',
        )
    if not salary.is_finite():
        return None, _row_error(
            row_number,
            'salary',
            f'"{salary_raw}" is not a number. Enter digits only, like 12000.',
        )
    if salary < 0:
        return None, _row_error(
            row_number,
            'salary',
            f'{salary_raw} is negative. Enter 0 or more.',
        )
    try:
        salary = salary_amount(salary)
    except ValueError:
        return None, _row_error(
            row_number,
            'salary',
            f'"{salary_raw}" is too large. Enter an amount below 10,000,000,000.',
        )

    return {
        'row': row_number,
        'name': name,
        'phone': phone,
        'phone_error_msg': phone_error_msg,
        'salary': salary,
    }, None


@wizard_bp.route('/quick-start')
@login_required
@role_required('owner', 'accountant')
def quick_start():
    """Show the Quick Start wizard page."""
    company = db.session.get(Company, _company_id())
    employee_count = Employee.query.filter_by(company_id=_company_id(), is_deleted=False).count()
    return render_template(
        'quick_start.html', company=company, employee_count=employee_count, salary_reasons=SALARY_REASONS
    )


@wizard_bp.route('/quick-start/check')
@login_required
@role_required('owner', 'accountant')
def quick_start_check():
    """Show the import reconciliation page: headcount and total basic salary."""
    company_id = _company_id()
    employees = Employee.query.filter_by(company_id=company_id, is_deleted=False).order_by(Employee.id).all()
    total_basic_salary = sum(
        (employee.basic_salary or Decimal('0.00') for employee in employees),
        Decimal('0.00'),
    ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

    imported_ids = [part.strip() for part in request.args.get('imported', '').split(',') if part.strip()][:500]

    imported = []
    if imported_ids:
        imported = (
            Employee.query.filter(
                Employee.company_id == company_id,
                Employee.is_deleted.is_(False),
                Employee.employee_id.in_(imported_ids),
            )
            .order_by(Employee.id)
            .all()
        )
    # A direct visit (or an old link) shows every active employee instead.
    showing_imported = bool(imported)
    if not imported:
        imported = employees

    imported_rows = [
        {
            'employee_id': employee.employee_id,
            'name': employee.name,
            'basic_salary': format(employee.basic_salary or Decimal('0.00'), '.2f'),
        }
        for employee in imported
    ]
    company = db.session.get(Company, company_id)
    return render_template(
        'quick_start_check.html',
        company=company,
        headcount=len(employees),
        total_basic_salary=format(total_basic_salary, '.2f'),
        imported_rows=imported_rows,
        showing_imported=showing_imported,
    )


@wizard_bp.route('/quick-start/import', methods=['POST'])
@login_required
@role_required('owner', 'accountant')
@limiter.limit('10 per minute')
def quick_import():
    """Import employees from JSON payload. Returns JSON."""
    data = request.get_json()
    if not isinstance(data, dict) or not isinstance(data.get('employees'), list) or not data.get('employees'):
        return jsonify({'status': 'error', 'message': 'No employee data provided'}), 400

    employees = data['employees']
    if len(employees) > 500:
        return jsonify({'status': 'error', 'message': 'Maximum 500 employees per import'}), 400

    skip_bad_rows = data.get('skip_bad_rows') in (True, 1, '1', 'true', 'True')

    # Validate the whole file before writing anything. Without the explicit
    # skip flag, one bad row means the import saves nothing.
    valid_rows = []
    errors = []
    for index, emp_data in enumerate(employees):
        row, error = _validate_row(index, emp_data)
        if error:
            errors.append(error)
        else:
            valid_rows.append(row)

    if errors and not skip_bad_rows:
        return jsonify(
            _error_payload(
                errors,
                f'{len(errors)} row(s) have errors. Nothing was imported. '
                'Fix the file and try again, or choose to skip the bad rows.',
            )
        ), 422

    if not valid_rows:
        return jsonify(
            _error_payload(
                errors,
                f'No employees were imported. All {len(errors)} row(s) had errors.',
                skipped=len(errors) if skip_bad_rows else 0,
            )
        ), 422

    company_id = _company_id()
    salary_reason = None

    # Whole-batch plan cap: check every employee that would be created before
    # writing anything. A batch that crosses the limit is refused in full, never
    # silently truncated.
    from payroll_engine.billing import check_employee_slot

    company = db.session.get(Company, company_id)
    if company is not None:
        slot_ok, slot_error = check_employee_slot(company, requested=len(valid_rows))
        if not slot_ok:
            # The cap blocks the whole batch, so report only that reason: the
            # UI must not tell the user to fix rows when upgrading is the fix.
            return jsonify(_error_payload([], f'{slot_error} Nothing was imported.')), 402

    # Collect ALL employee IDs ever used for this company (including
    # soft-deleted) once before the loop — generated IDs must never collide
    # with uq_employee_company_empid.
    used_ids = {
        row[0]
        for row in Employee.with_deleted().filter_by(company_id=company_id).with_entities(Employee.employee_id).all()
    }
    next_num = 1

    # The first row whose salary changes authorizes the run, exactly as before.
    for row in valid_rows:
        old_values, new_values = salary_values(None, row['salary'], Decimal('0'))
        row['old_values'] = old_values
        row['new_values'] = new_values
        if old_values and salary_reason is None:
            try:
                salary_reason = authorize_salary_change(company_id, current_user, None, data)
            except SalaryChangeRefusedError as refusal:
                record_salary_refusal(company_id, current_user.id, refusal)
                return jsonify(
                    {
                        'status': 'error',
                        'message': str(refusal),
                        'imported': 0,
                        'skipped': 0,
                        'total_basic_salary': '0.00',
                        'errors': [],
                        'total_errors': 0,
                        'row_errors': [],
                        'errors_truncated': False,
                        'errors_omitted': 0,
                        'errors_note': None,
                        'warnings': [],
                        'total_warnings': 0,
                    }
                ), refusal.status

    imported = 0
    warnings = []
    total_basic_salary = Decimal('0.00')
    new_employees = []

    for row in valid_rows:
        # Generate next unused employee ID (skips soft-deleted employees too)
        while f'EMP{next_num:03d}' in used_ids:
            next_num += 1
        emp_id = f'EMP{next_num:03d}'
        used_ids.add(emp_id)
        next_num += 1

        if row['phone_error_msg']:
            warnings.append(f'Row {row["row"]}: imported without phone ({row["phone_error_msg"]})')

        emp = Employee(
            employee_id=emp_id,
            name=row['name'],
            phone=row['phone'],
            basic_salary=row['salary'],
            allowances=Decimal('0'),
            company_id=company_id,
            employee_type='monthly',
        )
        db.session.add(emp)
        new_employees.append(emp)
        if row['old_values']:
            stage_salary_change(
                company_id,
                current_user,
                emp,
                salary_reason,
                row['old_values'],
                row['new_values'],
                action='employee_salary_changed',
            )
        imported += 1
        total_basic_salary += row['salary']

    db.session.commit()

    total_basic_salary = total_basic_salary.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    total_errors = len(errors)
    shown_errors = errors[:MAX_ROW_ERRORS]
    omitted = total_errors - len(shown_errors)
    errors_note = None
    if omitted:
        errors_note = f'{omitted} more row error(s) not shown. Fix the first {len(shown_errors)} and try again.'

    response = {
        'status': 'ok',
        'imported': imported,
        'skipped': total_errors if skip_bad_rows else 0,
        'total_basic_salary': format(total_basic_salary, '.2f'),
        'redirect_url': url_for(
            'wizard.quick_start_check',
            imported=','.join(employee.employee_id for employee in new_employees),
        ),
        'errors': [_format_row_error(error) for error in shown_errors],
        'total_errors': total_errors,
        'row_errors': shown_errors,
        'errors_truncated': bool(omitted),
        'errors_omitted': omitted,
        'errors_note': errors_note,
        'warnings': warnings[:10],
        'total_warnings': len(warnings),
    }
    return jsonify(response)
