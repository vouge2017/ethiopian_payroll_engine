"""Quick Start wizard blueprint — import employees from pasted data."""

import csv
import io
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import Blueprint, jsonify, render_template, request, send_file, url_for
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

EMPLOYEE_CSV_COLUMNS = ('name', 'phone', 'salary', 'tin', 'bank_or_telebirr')
EMPLOYEE_CSV_TEMPLATE_ROWS = (
    ('Abebe Kebede', '911234567', '8000', '1234567890', 'cbe:1000123456789'),
    ('Tigist Hailu', '922345678', '12000', '', 'telebirr:912345678'),
    ('Dawit Tesfaye', '933456789', '6000', '9876543210', ''),
)


def _row_error(row, column, message):
    return {'row': row, 'column': column, 'message': message}


def _format_row_error(error):
    return f'Row {error["row"]}, {error["column"]}: {error["message"]}'


def _error_payload(errors, message, *, skipped=0):
    """Build a 422 body with every row error.

    Imports are capped at 500 rows, so returning every error is bounded and
    avoids truncating realistic batches.
    """
    return {
        'status': 'error',
        'message': message,
        'imported': 0,
        'skipped': skipped,
        'total_basic_salary': '0.00',
        'errors': [_format_row_error(error) for error in errors],
        'total_errors': len(errors),
        'row_errors': errors,
        'errors_truncated': False,
        'errors_omitted': 0,
        'errors_note': None,
        'warnings': [],
        'total_warnings': 0,
    }


def _phone_key(phone):
    """Return a stable comparison key for a stored or submitted phone."""
    if phone is None:
        return None
    raw = str(phone).strip()
    if not raw:
        return None
    candidate = raw[1:] if raw.startswith('0') else raw
    from payroll_engine.models import validate_ethiopian_phone

    is_valid, normalized, _ = validate_ethiopian_phone(candidate)
    return normalized if is_valid else raw


def _name_key(name):
    """Return a case/whitespace-insensitive key for duplicate detection."""
    if not isinstance(name, str):
        return ''
    return ' '.join(name.split()).casefold()


def _existing_identity_index(company_id):
    rows = (
        Employee.query.filter_by(company_id=company_id, is_deleted=False)
        .with_entities(Employee.name, Employee.phone, Employee.tin)
        .all()
    )
    index = {'phones': {}, 'tins': {}, 'names': {}}
    for name, phone, tin in rows:
        label = name or 'existing employee'
        phone_key = _phone_key(phone)
        name_key = _name_key(name)
        tin_key = str(tin).strip() if tin not in (None, '') else None
        if phone_key:
            index['phones'][phone_key] = label
        if tin_key:
            index['tins'][tin_key] = label
        if name_key:
            index['names'].setdefault(name_key, set()).add(phone_key)
    return index


def _batch_identity_index():
    return {'phones': {}, 'tins': {}, 'names': {}}


def _duplicate_error(row, existing, batch):
    """Return a row error if the row duplicates an existing/batch employee."""
    row_number = row['row']
    phone_key = row['phone_key']
    if phone_key and phone_key in existing['phones']:
        return _row_error(
            row_number,
            'phone',
            f'Duplicate phone number {row["phone"]} matches existing employee '
            f'"{existing["phones"][phone_key]}". Each employee can only be imported once.',
        )
    if phone_key and phone_key in batch['phones']:
        return _row_error(
            row_number,
            'phone',
            f'Duplicate phone number {row["phone"]} also appears on row {batch["phones"][phone_key]}.',
        )

    tin = row['tin']
    if tin and tin in existing['tins']:
        return _row_error(
            row_number,
            'tin',
            f'Duplicate TIN {tin} matches existing employee "{existing["tins"][tin]}".',
        )
    if tin and tin in batch['tins']:
        return _row_error(
            row_number,
            'tin',
            f'Duplicate TIN {tin} also appears on row {batch["tins"][tin]}.',
        )

    name_key = row['name_key']
    if name_key:
        existing_phones = existing['names'].get(name_key, set())
        if existing_phones and (phone_key is None or None in existing_phones or phone_key in existing_phones):
            return _row_error(
                row_number,
                'name',
                f'Duplicate employee name "{row["name"]}" matches an existing employee. '
                'Add a different phone number or remove the duplicate row.',
            )
        batch_matches = batch['names'].get(name_key, {})
        if batch_matches and (phone_key is None or None in batch_matches or phone_key in batch_matches):
            first_row = batch_matches.get(phone_key)
            if first_row is None:
                first_row = batch_matches.get(None, min(batch_matches.values()))
            return _row_error(
                row_number,
                'name',
                f'Duplicate employee name "{row["name"]}" also appears on row {first_row}.',
            )
    return None


def _register_batch_identity(row, batch):
    phone_key = row['phone_key']
    if phone_key:
        batch['phones'][phone_key] = row['row']
    if row['tin']:
        batch['tins'][row['tin']] = row['row']
    if row['name_key']:
        batch['names'].setdefault(row['name_key'], {})[phone_key] = row['row']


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
    if len(name) > 100:
        return None, _row_error(row_number, 'name', 'Name must be 100 characters or fewer.')

    phone_raw = emp_data.get('phone')
    if phone_raw is None:
        phone_raw = ''
    elif not isinstance(phone_raw, str):
        if isinstance(phone_raw, (int, float)) and not isinstance(phone_raw, bool):
            phone_raw = str(phone_raw)
        else:
            return None, _row_error(row_number, 'phone', 'Phone must be a single number, like 911234567.')
    phone_raw = phone_raw.strip()

    phone = None
    if phone_raw:
        from payroll_engine.models import validate_ethiopian_phone

        # Accept the 10-digit form people paste from phones (e.g. 0911234567)
        # by stripping the leading 0 before validating.
        candidate = phone_raw[1:] if phone_raw.startswith('0') else phone_raw
        is_valid, normalized_phone, phone_error = validate_ethiopian_phone(candidate)
        if not is_valid:
            return None, _row_error(
                row_number,
                'phone',
                f'"{phone_raw}" is not a valid phone number. {phone_error}',
            )
        phone = normalized_phone

    tin_raw = emp_data.get('tin')
    tin = None
    if tin_raw is not None:
        if isinstance(tin_raw, str):
            tin = tin_raw.strip()
        elif isinstance(tin_raw, (int, float)) and not isinstance(tin_raw, bool):
            tin = str(tin_raw).strip()
        else:
            return None, _row_error(row_number, 'tin', 'TIN must be 9 or 10 digits.')
        if tin:
            if not tin.isdigit():
                return None, _row_error(row_number, 'tin', 'TIN must contain only digits.')
            if len(tin) not in (9, 10):
                return None, _row_error(
                    row_number,
                    'tin',
                    f'TIN must be 9 or 10 digits (got {len(tin)}).',
                )
        else:
            tin = None

    bank_raw = emp_data.get('bank_or_telebirr')
    bank_or_telebirr = ''
    if bank_raw is not None:
        if isinstance(bank_raw, str):
            bank_or_telebirr = bank_raw.strip()
        elif isinstance(bank_raw, (int, float)) and not isinstance(bank_raw, bool):
            bank_or_telebirr = str(bank_raw).strip()
        else:
            return None, _row_error(
                row_number,
                'bank_or_telebirr',
                'Bank or Telebirr details must be text.',
            )
        if len(bank_or_telebirr) > 100:
            return None, _row_error(
                row_number,
                'bank_or_telebirr',
                'Bank or Telebirr details must be 100 characters or fewer.',
            )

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
        'name_key': _name_key(name),
        'phone': phone,
        'phone_key': _phone_key(phone) if phone else None,
        'tin': tin,
        'bank_or_telebirr': bank_or_telebirr,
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


@wizard_bp.route('/quick-start/import/template.csv')
@login_required
@role_required('owner', 'accountant')
def employee_import_template():
    """Download the Employee CSV template with synthetic example rows."""
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(EMPLOYEE_CSV_COLUMNS)
    writer.writerows(EMPLOYEE_CSV_TEMPLATE_ROWS)
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8-sig')),
        mimetype='text/csv',
        as_attachment=True,
        download_name='employee_import_template.csv',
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
    company_id = _company_id()
    existing_identities = _existing_identity_index(company_id)
    batch_identities = _batch_identity_index()

    # Validate the whole file before writing anything. Without the explicit
    # skip flag, one bad row means the import saves nothing.
    valid_rows = []
    errors = []
    for index, emp_data in enumerate(employees):
        row, error = _validate_row(index, emp_data)
        if error:
            errors.append(error)
            continue
        duplicate_error = _duplicate_error(row, existing_identities, batch_identities)
        if duplicate_error:
            errors.append(duplicate_error)
            continue
        _register_batch_identity(row, batch_identities)
        valid_rows.append(row)

    if errors and not skip_bad_rows:
        return jsonify(
            _error_payload(
                errors,
                f'{len(errors)} row(s) have errors. 0 imported. Nothing was imported. '
                'Fix the file and try again, or explicitly choose to skip the bad rows.',
            )
        ), 422

    if not valid_rows:
        return jsonify(
            _error_payload(
                errors,
                f'No employees were imported. 0 imported, {len(errors)} skipped. '
                f'All {len(errors)} row(s) had errors.',
                skipped=len(errors) if skip_bad_rows else 0,
            )
        ), 422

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

        emp = Employee(
            employee_id=emp_id,
            name=row['name'],
            phone=row['phone'],
            basic_salary=row['salary'],
            allowances=Decimal('0'),
            bank_or_telebirr=row['bank_or_telebirr'],
            tin=row['tin'],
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
    skipped = len(errors) if skip_bad_rows else 0
    response = {
        'status': 'ok',
        'message': f'{imported} imported, {skipped} skipped.',
        'imported': imported,
        'skipped': skipped,
        'total_rows': len(employees),
        'total_basic_salary': format(total_basic_salary, '.2f'),
        'redirect_url': url_for(
            'wizard.quick_start_check',
            imported=','.join(employee.employee_id for employee in new_employees),
        ),
        'errors': [_format_row_error(error) for error in errors],
        'total_errors': len(errors),
        'row_errors': errors,
        'errors_truncated': False,
        'errors_omitted': 0,
        'errors_note': None,
        'warnings': warnings,
        'total_warnings': len(warnings),
    }
    return jsonify(response)
