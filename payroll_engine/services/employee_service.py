"""Employee service.

Extracted from employees_bp.py to separate business logic from HTTP handling.
"""

from datetime import datetime as dt
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from payroll_engine import db, shared
from payroll_engine.models import Company, Employee
from payroll_engine.services.readiness import format_bank_account, validate_bank_input
from payroll_engine.services.salary_changes import (
    SALARY_FIELDS,
    SalaryChangeRefusedError,
    require_salary_permission,
    salary_amount,
)

NEW_HIRE_REASON = 'new_hire'


class EmployeeResult:
    """Result of an employee operation."""

    def __init__(self, success, employee=None, error=None):
        self.success = success
        self.employee = employee
        self.error = error


def parse_employee_form(form_data):
    """Parse and validate employee form data. Returns (data, error).

    Supports both new structured bank fields (bank_provider, bank_account_number)
    and legacy bank_account field for backward compatibility.
    """
    emp_id = form_data.get('employee_id', '').strip()
    name = form_data.get('name', '').strip()
    # Ethiopian name structure
    first_name = form_data.get('first_name', '').strip()
    father_name = form_data.get('father_name', '').strip()
    grandfather_name = form_data.get('grandfather_name', '').strip()
    # If structured names provided, build full name from them
    if first_name:
        parts = [first_name, father_name, grandfather_name]
        name = ' '.join(p for p in parts if p)
    phone_raw = form_data.get('phone', '').strip()
    department = form_data.get('department', '').strip() or None
    position = form_data.get('position', '').strip() or None
    start_date_str = form_data.get('start_date', '').strip()
    tin = form_data.get('tin', '').strip() or None
    fayda_fin = form_data.get('fayda_fin', '').strip() or None
    employee_type = form_data.get('employee_type', 'monthly').strip()

    # Bank fields: new structured (bank_provider + bank_account_number) or legacy (bank_account)
    bank_provider = form_data.get('bank_provider', '').strip()
    bank_account_number = form_data.get('bank_account_number', '').strip()
    legacy_bank_account = form_data.get('bank_account', '').strip()

    try:
        basic = Decimal(form_data.get('basic_salary', '0') or '0')
        allow = Decimal(form_data.get('allowances', '0') or '0')
    except (InvalidOperation, ValueError):
        return None, 'Salary and allowances must be valid non-negative amounts.'
    try:
        daily_rate = Decimal(form_data.get('daily_rate', '0') or '0')
    except (InvalidOperation, ValueError):
        daily_rate = Decimal('0')

    if employee_type not in ('monthly', 'daily'):
        employee_type = 'monthly'

    from payroll_engine.models import validate_ethiopian_phone, validate_fayda_fin

    phone = None
    if phone_raw:
        # Try Ethiopian normalization first (for consistent storage)
        is_valid, normalized_phone, _ = validate_ethiopian_phone(phone_raw)
        if is_valid:
            phone = normalized_phone
        else:
            # Accept non-Ethiopian numbers as-is (international employees)
            cleaned = phone_raw.replace(' ', '')
            if len(cleaned) >= 7 and len(cleaned) <= 20 and cleaned.replace('+', '').replace('-', '').isdigit():
                phone = cleaned
            else:
                return None, 'Employee phone: invalid format. Enter 7-20 digits (Ethiopian or international).'

    # Validate Fayda FIN if provided
    if fayda_fin:
        is_valid_fin, normalized_fin, fin_error = validate_fayda_fin(fayda_fin)
        if not is_valid_fin:
            return None, f'Fayda FIN: {fin_error}'
        fayda_fin = normalized_fin

    start_date = None
    if start_date_str:
        try:
            start_date = dt.strptime(start_date_str, '%Y-%m-%d').date()
        except ValueError:
            return None, 'Invalid date format. Use YYYY-MM-DD.'

    if not name:
        return None, 'Employee name is required.'

    # Build bank_account from structured fields (new) or use legacy field
    bank_account = None
    if bank_provider or bank_account_number:
        # New structured fields provided
        if not bank_provider and bank_account_number:
            return None, 'Please select a bank or payment provider.'
        if bank_provider and not bank_account_number:
            return None, 'Account number or phone number is required.'
        is_valid, error = validate_bank_input(bank_provider, bank_account_number)
        if not is_valid:
            return None, error
        bank_account = format_bank_account(bank_provider, bank_account_number)
    elif legacy_bank_account:
        # Legacy field — accept as-is (validation happens at bank file generation)
        bank_account = legacy_bank_account

    return {
        'emp_id': emp_id,
        'name': name,
        'first_name': first_name or None,
        'father_name': father_name or None,
        'grandfather_name': grandfather_name or None,
        'phone': phone,
        'department': department,
        'position': position,
        'start_date': start_date,
        'basic': basic,
        'allowances': allow,
        'bank_account': bank_account,
        'tin': tin,
        'fayda_fin': fayda_fin,
        'employee_type': employee_type,
        'daily_rate': daily_rate,
    }, None


def save_new_employee(employee, actor, salary_reason):
    """Save a hire and its audit evidence together for both entry points."""
    try:
        amounts = {}
        for field in SALARY_FIELDS:
            value = getattr(employee, field)
            amounts[field] = salary_amount(value if value is not None else 0)
            setattr(employee, field, amounts[field])
    except (InvalidOperation, ValueError) as exc:
        raise SalaryChangeRefusedError(
            'Salary and allowances must be valid non-negative amounts.', 422, employee.employee_id
        ) from exc

    company_id = employee.company_id
    action = 'employee_added'
    details = {'employee_id': employee.employee_id, 'name': employee.name}
    try:
        if any(amounts.values()):
            require_salary_permission(company_id, actor, employee.employee_id)
            if salary_reason != NEW_HIRE_REASON:
                raise SalaryChangeRefusedError(
                    'Select New hire as the starting salary reason.', 422, employee.employee_id
                )
            action = 'employee_salary_changed'
            details.update(
                employee_name=employee.name,
                reason={'choice': NEW_HIRE_REASON},
                old_values=dict.fromkeys(SALARY_FIELDS),
                new_values={field: format(value, '.2f') for field, value in amounts.items()},
                effective_date=(employee.start_date or dt.now(ZoneInfo('Africa/Addis_Ababa')).date()).isoformat(),
            )
        db.session.add(employee)
        shared.create_audit_log(company_id=company_id, user_id=actor.id, action=action, details=details)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise


def create_employee(data, company_id, actor, salary_reason):
    """Create a new employee. Returns EmployeeResult."""
    # Billing tier cap (2026-08): plan limits employee count.
    from payroll_engine.billing import check_employee_slot

    company = db.session.get(Company, company_id)
    if company is not None:
        slot_ok, slot_error = check_employee_slot(company)
        if not slot_ok:
            return EmployeeResult(False, error=slot_error)

    emp_id = data['emp_id']

    # Auto-generate employee_id if not provided
    if not emp_id:
        last_emp = Employee.query.with_deleted().filter_by(company_id=company_id).order_by(Employee.id.desc()).first()
        if last_emp and last_emp.employee_id.startswith('EMP'):
            try:
                next_num = int(last_emp.employee_id[3:]) + 1
            except ValueError:
                next_num = 1
        else:
            next_num = 1
        emp_id = f'EMP{next_num:03d}'

    # Check for duplicate
    existing = Employee.query.with_deleted().filter_by(company_id=company_id, employee_id=emp_id).first()
    if existing:
        return EmployeeResult(False, error=f'Employee ID {emp_id} already exists.')

    emp = Employee(
        employee_id=emp_id,
        name=data['name'],
        first_name=data.get('first_name'),
        father_name=data.get('father_name'),
        grandfather_name=data.get('grandfather_name'),
        phone=data['phone'],
        department=data['department'],
        position=data['position'],
        start_date=data['start_date'],
        basic_salary=data['basic'],
        allowances=data['allowances'],
        bank_account=data['bank_account'],
        bank_or_telebirr=data['bank_account'] or '',
        tin=data['tin'],
        fayda_fin=data.get('fayda_fin'),
        employee_type=data['employee_type'],
        daily_rate=data['daily_rate'] if data['employee_type'] == 'daily' else None,
        company_id=company_id,
    )
    save_new_employee(emp, actor, salary_reason)

    return EmployeeResult(True, employee=emp)
