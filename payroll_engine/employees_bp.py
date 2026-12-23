"""Employees blueprint: employee CRUD, overtime, allowances, deductions, leave, termination."""

import csv
import io
import os
import uuid
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation

from flask import Blueprint, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from sqlalchemy.exc import IntegrityError

from payroll_engine import db, limiter
from payroll_engine.models import (
    Employee,
    EmployeeAllowance,
    EmployeeDeduction,
    FinalSettlement,
    Leave,
    LeaveBalance,
    OvertimeEntry,
    Payslip,
)
from payroll_engine.models_payroll_elements import (
    PayItemClassification,
    PayItemType,
    PayrollItemAssignment,
)
from payroll_engine.services.salary_changes import (
    SALARY_REASONS,
    SalaryChangeRefusedError,
    authorize_salary_change,
    record_salary_refusal,
    salary_amount,
    salary_values,
    stage_salary_change,
)
from payroll_engine.shared import _company_id, create_audit_log, create_notification, role_required

employees_bp = Blueprint('employees', __name__)


# ---------------------------------------------------------------------------
# Pay item catalog helpers (elements architecture)
#
# Every company is given its catalog when it is created (catalog.
# seed_company_catalog) and the b7c1d2e3f4a5 migration backfilled companies
# that predate that. As a last line of defence these helpers re-seed a missing
# catalog on demand instead of telling the user to run a CLI command. They read
# the per-company PayItemType rows so routes never hardcode an
# allowance/deduction type list or a regulatory rule.
# ---------------------------------------------------------------------------

#: Pay items the engine owns. Users may not create assignments for these
#: (AC5) — the engine derives pension and tax from basic salary every period.
SYSTEM_MANAGED_KEYS = frozenset({'income_tax', 'employee_pension', 'employer_pension'})


def _ensure_catalog(company_id):
    """Seed the company's catalog if it has none of its template rows yet.

    Idempotent and a no-op (two SELECTs inside the seeder) once seeded. Returns
    the number of company rows created. Commits only when it actually created
    rows, so calling it never flushes unrelated pending work in the request.
    """
    from payroll_engine.catalog import seed_company_catalog

    if company_id is None:
        return 0
    result = seed_company_catalog(company_id, commit=False)
    if result['created'] or result['system_created']:
        db.session.commit()
    return result['created']


def company_pay_items(classification=None, include_system=False):
    """Active PayItemType rows for the current company, newest catalog first.

    Args:
        classification: optional PayItemClassification to filter by.
        include_system: when True also returns the system catalog rows
            (company_id IS NULL), e.g. for display. Assigning to them is
            still rejected by assert_assignable_item.

    A company with no catalog rows at all is seeded on demand first.
    """
    company_id = _company_id()
    if company_id is not None and not PayItemType.query.filter_by(company_id=company_id).first():
        _ensure_catalog(company_id)
    q = PayItemType.query.filter(
        PayItemType.is_active.is_(True),
        db.or_(
            PayItemType.company_id == company_id,
            PayItemType.company_id.is_(None) if include_system else False,
        ),
    )
    if classification is not None:
        q = q.filter(PayItemType.classification == classification)
    return q.order_by(PayItemType.sort_order, PayItemType.id).all()


def assert_assignable_item(item_key):
    """Return the PayItemType for item_key, or None after flashing why not.

    Enforces that the key exists in the ACTIVE company catalog and that it is
    not an engine-managed system item (AC5). A standard catalog key that the
    company is missing (company created before catalog seeding) is seeded on
    demand rather than rejected.
    """
    company_id = _company_id()
    item = PayItemType.query.filter_by(company_id=company_id, key=item_key, is_active=True).first()
    if item is None and _ensure_catalog(company_id):
        item = PayItemType.query.filter_by(company_id=company_id, key=item_key, is_active=True).first()
    if item is None:
        flash(
            f'"{item_key}" is not an active pay item in your company catalog. Pick a different item.',
            'danger',
        )
        return None
    if item.key in SYSTEM_MANAGED_KEYS or item.is_system:
        flash(
            f'"{item.name_en}" is calculated by the system each period and cannot be '
            'assigned manually. Remove the assignment from the pay item settings instead.',
            'danger',
        )
        return None
    return item


@employees_bp.before_request
def _require_login():
    """Only the token-based employee invitation is public."""
    if request.endpoint == 'employees.accept_invite':
        return None
    return login_required(lambda: None)()


# --- Employees ---


@employees_bp.route('/employees')
@role_required('owner', 'accountant')
def list_employees():
    """List employees for the current company."""
    search = request.args.get('q', '').strip()
    selected_dept = request.args.get('dept', '').strip()
    page = request.args.get('page', 1, type=int)
    # Filter out soft-deleted employees by default
    show_archived = request.args.get('archived', '') == '1'
    from sqlalchemy.orm import defer

    employee_query = Employee.query.with_deleted() if show_archived else Employee.query
    query = employee_query.options(
        defer(Employee.bank_account),
        defer(Employee.tin),
        defer(Employee.fayda_fin),
    ).filter_by(company_id=_company_id())
    query = query.filter_by(is_deleted=show_archived)
    if search:
        query = query.filter(db.or_(Employee.name.ilike(f'%{search}%'), Employee.employee_id.ilike(f'%{search}%')))
    if selected_dept:
        query = query.filter(Employee.department == selected_dept)

    # Get all departments for the filter dropdown
    departments = [
        r[0]
        for r in employee_query.with_entities(Employee.department)
        .filter(
            Employee.company_id == _company_id(),
            Employee.is_deleted == show_archived,
            Employee.department.isnot(None),
            Employee.department != '',
        )
        .distinct()
        .order_by(Employee.department)
        .all()
    ]

    pagination = query.order_by(Employee.name).paginate(page=page, per_page=20, error_out=False)
    return render_template(
        'employees.html',
        employees=pagination.items,
        pagination=pagination,
        search=search,
        departments=departments,
        selected_dept=selected_dept,
        year=date.today().year,
        show_archived=show_archived,
    )


@employees_bp.route('/employees/export')
@role_required('owner', 'accountant')
def export_employees():
    """Export employee list as CSV."""
    from payroll_engine.models import Company

    company = db.session.get(Company, _company_id())
    employees = Employee.query.filter_by(company_id=_company_id(), is_deleted=False).order_by(Employee.name).all()

    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(
        [
            'Employee ID',
            'Name',
            'Phone',
            'Department',
            'Position',
            'Start Date',
            'Basic Salary',
            'Allowances',
            'Employee Type',
            'Bank/Telebirr',
            'TIN',
        ]
    )
    for emp in employees:
        writer.writerow(
            [
                emp.employee_id,
                emp.name,
                emp.phone or '',
                emp.department or '',
                emp.position or '',
                emp.start_date.isoformat() if emp.start_date else '',
                str(emp.basic_salary),
                str(emp.allowances),
                emp.employee_type,
                emp.bank_or_telebirr or '',
                emp.tin or '',
            ]
        )

    output.seek(0)
    filename = f'employees_{company.name}_{date.today().isoformat()}.csv'
    return send_file(
        io.BytesIO(output.getvalue().encode('utf-8')),
        mimetype='text/csv',
        as_attachment=True,
        download_name=filename,
    )


@employees_bp.route('/employees/<int:emp_id>/invite', methods=['POST'])
@role_required('owner', 'accountant')
def generate_invite(emp_id):
    """Generate an invite link for an employee to self-register."""
    import secrets
    from datetime import timedelta

    emp = Employee.query.filter_by(id=emp_id, company_id=_company_id(), is_deleted=False).first_or_404()

    if emp.user_id:
        flash('This employee already has an account.', 'warning')
        return redirect(url_for('employees.employee_detail', emp_id=emp.id))

    # Generate token
    token = secrets.token_urlsafe(32)
    emp.invite_token = token
    emp.invite_expires = datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=48)
    db.session.commit()

    invite_url = f'{request.host_url}employees/accept-invite/{token}'

    create_notification(
        company_id=_company_id(),
        user_id=current_user.id,
        message=f'Invite link generated for {emp.name}. Share it with them.',
        type='info',
    )
    db.session.commit()

    flash(f'Invite link generated for {emp.name}. Share this link: {invite_url}', 'success')
    return redirect(url_for('employees.employee_detail', emp_id=emp.id))


@employees_bp.route('/employees/accept-invite/<token>', methods=['GET', 'POST'])
@limiter.limit('10 per minute')
def accept_invite(token):
    """Employee accepts invite and creates their account."""
    from flask import session

    from payroll_engine.i18n import get_string
    from payroll_engine.models import User
    from payroll_engine.password_policy import check_password_strength

    def message(key):
        return get_string(key, session.get('language', 'en'))

    # A public invitation is scoped by its secret capability, not a signed-in
    # company's context. Lock POSTs so concurrent attempts consume it once.
    invitation = db.select(Employee).where(Employee.invite_token == token, Employee.is_deleted.is_(False))
    if request.method == 'POST':
        invitation = invitation.with_for_update()
    emp = db.session.execute(invitation).scalar_one_or_none()
    if not emp or not emp.invite_expires:
        flash(message('invite_invalid'), 'danger')
        return redirect(url_for('auth.login'))

    if datetime.now(UTC).replace(tzinfo=None) > emp.invite_expires:
        flash(message('invite_expired'), 'danger')
        return redirect(url_for('auth.login'))

    if emp.user_id:
        flash(message('invite_already_linked'), 'info')
        return redirect(url_for('auth.login'))

    if request.method == 'POST':
        phone = request.form.get('phone', '').strip()
        password = request.form.get('password', '')
        password2 = request.form.get('password2', '')

        if not phone or not password:
            flash(message('invite_required'), 'danger')
            return render_template('auth/accept_invite.html', token=token, emp=emp)

        if password != password2:
            flash(message('invite_match_bad'), 'danger')
            return render_template('auth/accept_invite.html', token=token, emp=emp)

        is_strong, error = check_password_strength(password)
        if not is_strong:
            basic_errors = {
                'Password must be at least 8 characters.': 'invite_password_short',
                'Password is too long (max 128 characters).': 'invite_password_long',
                'Password must contain at least one uppercase letter.': 'invite_password_upper',
                'Password must contain at least one lowercase letter.': 'invite_password_lower',
                'Password must contain at least one digit.': 'invite_password_digit',
                'Password must contain at least one symbol (e.g. @#$%!&*).': 'invite_password_symbol',
            }
            localized_error = message(basic_errors.get(error, 'invite_password_predictable'))
            flash(localized_error if session.get('language') == 'am' else error, 'danger')
            return render_template('auth/accept_invite.html', token=token, emp=emp)

        # Validate phone format
        from payroll_engine.models import validate_ethiopian_phone

        is_valid, normalized_phone, _ = validate_ethiopian_phone(phone)
        if not is_valid:
            flash(message('invite_phone_hint'), 'danger')
            return render_template('auth/accept_invite.html', token=token, emp=emp)

        # Check duplicate phone
        if User.query.filter_by(phone=normalized_phone).first():
            flash(message('invite_duplicate_phone'), 'danger')
            return render_template('auth/accept_invite.html', token=token, emp=emp)

        # Create user account
        user = User(
            phone=normalized_phone,
            company_id=emp.company_id,
            role='employee',
        )
        user.set_password(password)
        db.session.add(user)
        try:
            db.session.flush()
            # Account creation and invitation consumption are one transaction.
            emp.user_id = user.id
            emp.invite_token = None
            emp.invite_expires = None
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            # Different invitations can race after the phone precheck. Only
            # recover a duplicate phone; unrelated database errors must surface.
            if not User.query.filter_by(phone=normalized_phone).first():
                raise
            flash(message('invite_duplicate_phone'), 'danger')
            return render_template('auth/accept_invite.html', token=token, emp=emp)

        flash(message('invite_created'), 'success')
        return redirect(url_for('auth.login'))

    return render_template('auth/accept_invite.html', token=token, emp=emp)


@employees_bp.route('/employees/add', methods=['GET', 'POST'])
@role_required('owner', 'accountant')
def add_employee():
    """Add a new employee manually."""
    from payroll_engine.billing import employee_cap_status
    from payroll_engine.models import Company
    from payroll_engine.services.employee_service import NEW_HIRE_REASON, create_employee, parse_employee_form

    def render_add(status=200, cap=None):
        return render_template(
            'add_employee.html', year=date.today().year, new_hire_reason=NEW_HIRE_REASON, employee_cap=cap
        ), status

    # Employee plan cap facts for the inline notice (free plan at cap etc.).
    company = None
    if _company_id() is not None:
        company = db.session.get(Company, _company_id())
    cap_status = employee_cap_status(company) if company is not None else None

    if request.method == 'POST':
        company_id = _company_id()
        data, error = parse_employee_form(request.form)
        if error:
            flash(error, 'danger')
            return render_add(400, cap=cap_status)

        try:
            result = create_employee(data, company_id, current_user, request.form.get('salary_reason'))
        except SalaryChangeRefusedError as refusal:
            record_salary_refusal(company_id, current_user.id, refusal)
            flash(str(refusal), 'danger')
            return render_add(refusal.status, cap=cap_status)
        if not result.success:
            flash(result.error, 'danger')
            return render_add(400, cap=cap_status)

        name = data['name']

        # Fire webhook
        try:
            from payroll_engine.webhooks import fire_webhook

            fire_webhook(
                _company_id(),
                'employee.created',
                {
                    'employee_id': data.get('employee_id'),
                    'name': name,
                    'department': data.get('department'),
                    'basic_salary': float(data.get('basic_salary', 0)),
                },
            )
        except Exception:
            pass

        flash(f'{name} added to your team! You can now include them in payroll runs.', 'success')
        return redirect(url_for('employees.list_employees'))

    return render_add(cap=cap_status)


@employees_bp.route('/employees/bulk-fix-missing', methods=['GET', 'POST'])
@role_required('owner', 'accountant')
def bulk_fix_missing():
    """Bulk fix missing TIN and bank details for incomplete employees."""
    from payroll_engine import shared
    from payroll_engine.models import Company
    from payroll_engine.services.readiness import (
        employee_bank_value,
        format_bank_account,
        get_incomplete_employees,
        is_valid_bank_format,
        parse_stored_bank,
        validate_bank_input,
    )

    company_id = _company_id()
    company = db.session.get(Company, company_id)

    def build_employee_rows(incomplete_employees):
        rows = []
        for emp in incomplete_employees:
            bank_raw = employee_bank_value(emp)
            provider, account = parse_stored_bank(bank_raw)
            rows.append(
                {
                    'id': emp.id,
                    'employee_id': emp.employee_id,
                    'name': emp.name,
                    'tin': emp.tin or '',
                    'missing_tin': not str(emp.tin or '').strip(),
                    'missing_bank': not bank_raw,
                    'invalid_bank': bool(bank_raw) and not is_valid_bank_format(bank_raw),
                    'bank_provider': (provider or '').lower(),
                    'bank_account_number': account or '',
                    'bank_raw': bank_raw,
                }
            )
        return rows

    if request.method == 'POST':
        # Validate every submitted row before mutating any employee so a bad
        # row never leaves a partially applied bulk fix.
        errors = []
        requested_ids = []
        seen_ids = set()
        for raw_id in request.form.getlist('emp_id'):
            try:
                emp_id = int(raw_id)
            except (TypeError, ValueError):
                continue
            if emp_id not in seen_ids:
                seen_ids.add(emp_id)
                requested_ids.append(emp_id)

        employees_by_id = {}
        if requested_ids:
            locked = (
                Employee.query.filter_by(company_id=company_id, is_deleted=False)
                .filter(Employee.id.in_(requested_ids))
                .with_for_update()
                .all()
            )
            employees_by_id = {emp.id: emp for emp in locked}

        pending_updates = []
        for emp_id in requested_ids:
            emp = employees_by_id.get(emp_id)
            if emp is None:
                # Unknown or another tenant's employee id is ignored.
                continue

            tin = (request.form.get(f'tin_{emp_id}', '') or '').strip() or None
            bank_provider = (request.form.get(f'bank_provider_{emp_id}', '') or '').strip().lower()
            bank_account_number = (request.form.get(f'bank_account_number_{emp_id}', '') or '').strip()
            legacy_bank_account = (request.form.get(f'bank_account_{emp_id}', '') or '').strip()
            existing_bank = employee_bank_value(emp)
            existing_tin = str(emp.tin or '').strip() or None

            row_errors = []
            if not existing_tin and not tin:
                row_errors.append('TIN is required.')

            new_bank = None
            if bank_provider or bank_account_number:
                if not bank_provider:
                    row_errors.append('Please select a bank or payment provider.')
                elif not bank_account_number:
                    row_errors.append('Account number or phone number is required.')
                else:
                    is_valid, error = validate_bank_input(bank_provider, bank_account_number)
                    if not is_valid:
                        row_errors.append(error)
                    else:
                        new_bank = format_bank_account(bank_provider, bank_account_number)
            elif legacy_bank_account:
                new_bank = legacy_bank_account
            else:
                if not existing_bank:
                    row_errors.append('Bank or payment provider is required.')
                elif not is_valid_bank_format(existing_bank):
                    row_errors.append(
                        'Select a supported bank or payment provider to fix the invalid bank format.'
                    )

            if row_errors:
                errors.extend(f'{emp.name}: {message}' for message in row_errors)
                continue

            changes = {}
            if tin is not None and tin != existing_tin:
                changes['tin_changed'] = {'old': existing_tin or '', 'new': tin}
            bank_changed = new_bank is not None and new_bank != existing_bank
            if bank_changed:
                changes['bank_account_changed'] = {'old': existing_bank or 'Cash', 'new': new_bank}
            if changes:
                pending_updates.append(
                    (
                        emp,
                        tin if 'tin_changed' in changes else None,
                        new_bank if bank_changed else None,
                        changes,
                    )
                )

        if errors:
            for error in errors:
                flash(error, 'danger')
            incomplete = get_incomplete_employees(company_id)
            return (
                render_template(
                    'bulk_fix_missing.html',
                    employee_rows=build_employee_rows(incomplete),
                    year=date.today().year,
                    company=company,
                ),
                400,
            )

        updated_count = len(pending_updates)
        if pending_updates:
            try:
                for emp, new_tin, new_bank, _changes in pending_updates:
                    if new_tin is not None:
                        emp.tin = new_tin
                    if new_bank is not None:
                        emp.bank_account = new_bank
                        emp.bank_or_telebirr = new_bank
                for emp, _new_tin, _new_bank, changes in pending_updates:
                    for change_type, details in changes.items():
                        shared.create_audit_log(
                            company_id=company_id,
                            user_id=current_user.id,
                            action=change_type,
                            details={
                                'employee_id': emp.employee_id,
                                'employee_name': emp.name,
                                **details,
                            },
                        )
                db.session.commit()
            except Exception:
                db.session.rollback()
                raise
            from payroll_engine import trust_cache

            trust_cache.invalidate_trust_cache(company_id)
            flash(f'Updated {updated_count} employee(s).', 'success')
        else:
            flash('No changes made.', 'info')

        return redirect(url_for('employees.bulk_fix_missing'))

    # GET: show incomplete employees
    incomplete = get_incomplete_employees(company_id)
    return render_template(
        'bulk_fix_missing.html',
        employee_rows=build_employee_rows(incomplete),
        year=date.today().year,
        company=company,
    )


@employees_bp.route('/employees/<int:emp_id>/edit', methods=['GET', 'POST'])
@role_required('owner', 'accountant')
def edit_employee(emp_id):
    """Edit an employee. Logs salary and bank account changes to audit trail."""
    company_id = _company_id()
    query = Employee.query.filter_by(id=emp_id, company_id=company_id, is_deleted=False)
    if request.method == 'POST':
        query = query.with_for_update()
    emp = query.first_or_404()

    from payroll_engine.services.readiness import employee_bank_value, parse_stored_bank

    def render_edit(status=200):
        existing_bank = employee_bank_value(emp)
        stored_provider, stored_account = parse_stored_bank(existing_bank)
        provider_value = (stored_provider or '').strip().lower()
        account_value = stored_account or ''
        if request.method == 'POST':
            bank_fields_submitted = any(
                key in request.form for key in ('bank_provider', 'bank_account_number', 'bank_account')
            )
            if bank_fields_submitted:
                submitted_provider = (request.form.get('bank_provider') or '').strip().lower()
                submitted_account = (request.form.get('bank_account_number') or '').strip()
                submitted_legacy = (request.form.get('bank_account') or '').strip()
                if not submitted_provider and not submitted_account and submitted_legacy:
                    parsed_provider, parsed_account = parse_stored_bank(submitted_legacy)
                    submitted_provider = (parsed_provider or '').strip().lower()
                    submitted_account = parsed_account or ''
                provider_value = submitted_provider
                account_value = submitted_account
        return render_template(
            'edit_employee.html',
            employee=emp,
            year=date.today().year,
            salary_reasons=SALARY_REASONS,
            existing_bank=existing_bank,
            bank_prefill_provider=provider_value,
            bank_prefill_account=account_value,
        ), status

    if request.method == 'POST':
        name = request.form.get('name', '').strip()
        # Ethiopian name structure
        first_name = request.form.get('first_name', '').strip()
        father_name = request.form.get('father_name', '').strip()
        grandfather_name = request.form.get('grandfather_name', '').strip()
        if first_name:
            parts = [first_name, father_name, grandfather_name]
            name = ' '.join(p for p in parts if p)
        phone_raw = request.form.get('phone', '').strip()
        from decimal import InvalidOperation

        try:
            basic = salary_amount(request.form.get('basic_salary', emp.basic_salary))
            allow = salary_amount(request.form.get('allowances', emp.allowances))
        except (InvalidOperation, ValueError):
            flash('Salary and allowances must be valid non-negative amounts.', 'danger')
            return render_edit(422)
        department = request.form.get('department', '').strip() or None
        position = request.form.get('position', '').strip() or None
        tin = request.form.get('tin', '').strip() or None
        fayda_fin = request.form.get('fayda_fin', '').strip() or None

        # Bank fields: new structured (bank_provider + bank_account_number) or legacy (bank_account)
        bank_provider = request.form.get('bank_provider', '').strip()
        bank_account_number = request.form.get('bank_account_number', '').strip()
        legacy_bank_account = request.form.get('bank_account', '').strip()
        bank_fields_submitted = any(
            key in request.form for key in ('bank_provider', 'bank_account_number', 'bank_account')
        )

        # Validate and normalize phone
        from payroll_engine.models import validate_ethiopian_phone, validate_fayda_fin
        from payroll_engine.services.readiness import format_bank_account, validate_bank_input

        if phone_raw:
            # Try Ethiopian normalization first
            is_valid, normalized_phone, _ = validate_ethiopian_phone(phone_raw)
            if is_valid:
                phone = normalized_phone
            else:
                # Accept non-Ethiopian numbers as-is
                cleaned = phone_raw.replace(' ', '')
                if len(cleaned) >= 7 and len(cleaned) <= 20 and cleaned.replace('+', '').replace('-', '').isdigit():
                    phone = cleaned
                else:
                    flash('Employee phone: invalid format. Enter 7-20 digits.', 'danger')
                    return render_edit(400)
        else:
            phone = None

        if not name:
            flash('Employee name is required.', 'danger')
            return render_edit(400)

        # Build bank_account from structured fields (new) or use legacy field
        bank_account = None
        if bank_provider or bank_account_number:
            # New structured fields provided
            if not bank_provider and bank_account_number:
                flash('Please select a bank or payment provider.', 'danger')
                return render_edit(400)
            if bank_provider and not bank_account_number:
                flash('Account number or phone number is required.', 'danger')
                return render_edit(400)
            is_valid, error = validate_bank_input(bank_provider, bank_account_number)
            if not is_valid:
                flash(error, 'danger')
                return render_edit(400)
            bank_account = format_bank_account(bank_provider, bank_account_number)
        elif legacy_bank_account:
            # Legacy field — accept as-is (validation happens at bank file generation)
            bank_account = legacy_bank_account
        elif bank_fields_submitted:
            # Bank fields were submitted and left blank: clear the saved bank.
            bank_account = None
        else:
            # Older edit forms omit bank fields entirely; preserve what was saved.
            bank_account = employee_bank_value(emp) or None

        # Track changes for audit log
        changes = {}

        # Salary change
        old_basic = emp.basic_salary
        old_allow = emp.allowances
        old_values, new_values = salary_values(emp, basic, allow)
        reason = None
        if old_values:
            try:
                reason = authorize_salary_change(company_id, current_user, emp, request.form)
            except SalaryChangeRefusedError as refusal:
                record_salary_refusal(company_id, current_user.id, refusal)
                flash(str(refusal), 'danger')
                return render_edit(refusal.status)
            changes['salary_changed'] = {
                'old_basic': old_basic,
                'new_basic': basic,
                'old_allowances': old_allow,
                'new_allowances': allow,
                'old_gross': old_basic + old_allow,
                'new_gross': basic + allow,
            }

        # Bank account change
        old_bank = employee_bank_value(emp)
        new_bank = bank_account or ''
        if old_bank != new_bank:
            changes['bank_account_changed'] = {
                'old': old_bank or 'Cash',
                'new': new_bank or 'Cash',
            }

        # TIN change
        old_tin = emp.tin or ''
        new_tin = tin or ''
        if old_tin != new_tin:
            changes['tin_changed'] = {
                'old': old_tin,
                'new': new_tin,
            }

        # Fayda FIN change
        old_fin = emp.fayda_fin or ''
        new_fin = fayda_fin or ''
        if old_fin != new_fin:
            # Validate if provided
            if fayda_fin:
                is_valid_fin, normalized_fin, fin_error = validate_fayda_fin(fayda_fin)
                if not is_valid_fin:
                    flash(f'Fayda FIN: {fin_error}', 'danger')
                    return render_edit(400)
                fayda_fin = normalized_fin
                new_fin = fayda_fin
            changes['fayda_fin_changed'] = {
                'old': old_fin,
                'new': new_fin,
            }

        # Name change
        old_name = emp.name
        if name != old_name:
            changes['name_changed'] = {
                'old': old_name,
                'new': name,
            }

        # Apply changes
        emp.name = name
        emp.first_name = first_name or None
        emp.father_name = father_name or None
        emp.grandfather_name = grandfather_name or None
        emp.phone = phone
        emp.basic_salary = basic
        emp.allowances = allow
        emp.department = department
        emp.position = position
        emp.tin = tin
        emp.fayda_fin = fayda_fin
        emp.bank_account = bank_account
        emp.bank_or_telebirr = bank_account or ''

        try:
            # Log to audit trail (one entry per changed field)
            for change_type, details in changes.items():
                if change_type == 'salary_changed':
                    stage_salary_change(
                        company_id,
                        current_user,
                        emp,
                        reason,
                        old_values,
                        new_values,
                        action=change_type,
                        details=details,
                    )
                    continue
                create_audit_log(
                    company_id=_company_id(),
                    user_id=current_user.id,
                    action=change_type,
                    details={
                        'employee_id': emp.employee_id,
                        'employee_name': name,
                        **details,
                    },
                )

            db.session.commit()
        except Exception:
            db.session.rollback()
            raise
        from payroll_engine import trust_cache

        trust_cache.invalidate_trust_cache(_company_id())

        if changes:
            # Fire webhook for significant changes
            try:
                from payroll_engine.webhooks import fire_webhook

                webhook_data = {
                    'employee_id': emp.employee_id,
                    'employee_name': name,
                    'fields_changed': list(changes.keys()),
                }
                if 'salary_changed' in changes:
                    webhook_data['old_basic'] = float(changes['salary_changed'].get('old_basic', 0))
                    webhook_data['new_basic'] = float(changes['salary_changed'].get('new_basic', 0))
                fire_webhook(_company_id(), 'employee.updated', webhook_data)
            except Exception:
                pass

            field_names = [c.replace('_', ' ') for c in changes]
            flash(f"{name}'s profile updated: {', '.join(field_names)}.", 'success')
        else:
            flash(f'No changes for {name}.', 'info')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))

    return render_edit()


@employees_bp.route('/employees/<int:emp_id>')
@role_required('owner', 'accountant')
def employee_detail(emp_id):
    """Show employee details."""
    from payroll_engine.overtime import calculate_overtime_pay, get_overtime_rates, get_overtime_type_label

    emp = Employee.query.filter_by(id=emp_id, company_id=_company_id(), is_deleted=False).first_or_404()
    page = request.args.get('page', 1, type=int)
    payslips_pagination = (
        Payslip.query.filter_by(employee_id=emp.id, company_id=emp.company_id)
        .order_by(Payslip.generated_at.desc())
        .paginate(page=page, per_page=12, error_out=False)
    )
    payslips = payslips_pagination.items
    # Overtime entries for current month
    today = date.today()
    month_start = today.replace(day=1)
    overtime_entries = (
        OvertimeEntry.query.filter_by(employee_id=emp.id, company_id=_company_id())
        .filter(OvertimeEntry.date >= month_start)
        .order_by(OvertimeEntry.date.desc())
        .all()
    )
    # Calculate pay for each entry
    overtime_data = []
    total_ot_hours = 0
    total_ot_pay = Decimal('0')
    for entry in overtime_entries:
        rates = get_overtime_rates(entry.date)
        pay = calculate_overtime_pay(emp.basic_salary, entry.hours, entry.overtime_type, for_date=entry.date)
        overtime_data.append(
            {
                'entry': entry,
                'pay': pay,
                'rate': rates.get(entry.overtime_type, Decimal('1')),
                'label': get_overtime_type_label(entry.overtime_type, entry.date),
            }
        )
        total_ot_hours += entry.hours
        total_ot_pay += pay
    # Deductions
    deductions = (
        EmployeeDeduction.query.filter_by(employee_id=emp.id, company_id=_company_id())
        .order_by(EmployeeDeduction.created_at.desc())
        .all()
    )
    active_deductions = [d for d in deductions if d.is_active]
    inactive_deductions = [d for d in deductions if not d.is_active]
    active_assignment_deductions = (
        db.session.query(PayrollItemAssignment)
        .join(PayItemType, PayrollItemAssignment.pay_item_type_id == PayItemType.id)
        .filter(
            PayrollItemAssignment.company_id == _company_id(),
            PayrollItemAssignment.employee_id == emp.id,
            PayrollItemAssignment.is_active.is_(True),
            PayrollItemAssignment.tracking_mode == 'declining',
            PayrollItemAssignment.remaining_balance > 0,
            PayItemType.classification == PayItemClassification.DEDUCTION,
        )
        .order_by(PayrollItemAssignment.id.asc())
        .all()
    )
    years = today.year
    from payroll_engine.services import employee_assignments as ea

    _ensure_catalog(emp.company_id)
    overtime_rates = get_overtime_rates(today)
    return render_template(
        'employee_detail.html',
        assignment_rows=ea.employee_view(emp.company_id, emp, today),
        assignable_items=ea.assignable_items(emp.company_id),
        assignment_modes=ea.MODES,
        assignment_mode_labels=ea.MODE_LABELS,
        legacy_allowance_total=(
            ea.legacy_allowance_total(emp) if not ea.has_catalog_earning(emp.company_id, emp.id) else Decimal('0')
        ),
        today=today,
        employee=emp,
        payslips=payslips,
        payslips_pagination=payslips_pagination,
        year=years,
        overtime_data=overtime_data,
        total_ot_hours=round(total_ot_hours, 2),
        total_ot_pay=round(total_ot_pay, 2),
        overtime_types=[(key, get_overtime_type_label(key, today)) for key in overtime_rates],
        overtime_rate_summary=', '.join(get_overtime_type_label(key, today) for key in overtime_rates),
        deductions=deductions,
        active_deductions=active_deductions,
        inactive_deductions=inactive_deductions,
        active_assignment_deductions=active_assignment_deductions,
        deduction_types=[(i.key, i.name_en) for i in company_pay_items(PayItemClassification.DEDUCTION)],
        allowance_records=emp.allowance_records,
        # Per-company catalog drives the dropdowns. The legacy
        # EmployeeAllowance.ALLOWANCE_TYPES / TAX_TREATMENTS class enums are no
        # longer consulted; tax treatment now comes from the PayItemType row.
        allowance_types=[(i.key, i.name_en) for i in company_pay_items(PayItemClassification.EARNING)],
        tax_treatments=[],
    )


@employees_bp.route('/employees/<int:emp_id>/overtime', methods=['POST'])
@role_required('owner', 'accountant')
def add_overtime(emp_id):
    """Add overtime entry for an employee."""
    emp = Employee.query.filter_by(id=emp_id, company_id=_company_id(), is_deleted=False).first_or_404()
    ot_date = request.form.get('date')
    hours = request.form.get('hours', type=float)
    ot_type = request.form.get('overtime_type', 'day')
    if not ot_date or not hours or hours <= 0:
        flash('Valid date and hours required.', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))
    if hours > 24:
        flash('Cannot exceed 24 hours in a single day.', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))
    entry = OvertimeEntry(
        company_id=_company_id(),
        employee_id=emp.id,
        date=date.fromisoformat(ot_date),
        hours=hours,
        overtime_type=ot_type,
    )
    db.session.add(entry)
    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())
    flash(f'Overtime added: {hours}h {ot_type} on {ot_date}.', 'success')
    return redirect(url_for('employees.employee_detail', emp_id=emp_id))


@employees_bp.route('/overtime/<int:entry_id>/delete', methods=['POST'])
@role_required('owner', 'accountant')
def delete_overtime(entry_id):
    """Delete an overtime entry."""
    entry = OvertimeEntry.query.filter_by(id=entry_id, company_id=_company_id()).first_or_404()
    emp_id = entry.employee_id
    db.session.delete(entry)
    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())
    flash('Overtime entry deleted.', 'info')
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': True, 'message': 'Overtime entry deleted.', 'entry_id': entry_id})
    return redirect(url_for('employees.employee_detail', emp_id=emp_id))


# --- Employee Allowances ---


@employees_bp.route('/employees/<int:emp_id>/allowances/add', methods=['POST'])
@role_required('owner', 'accountant')
def add_allowance(emp_id):
    """Add an allowance to an employee with tax treatment."""
    from decimal import Decimal, InvalidOperation

    emp = Employee.query.filter_by(id=emp_id, company_id=_company_id(), is_deleted=False).first_or_404()

    allowance_type = request.form.get('allowance_type', '').strip()
    amount_str = request.form.get('amount', '0').strip()

    # Validate against the COMPANY CATALOG, not a class-level enum.
    item = assert_assignable_item(allowance_type)
    if item is None:
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))
    if item.classification != PayItemClassification.EARNING:
        flash(f'"{item.name_en}" is not an earning and cannot be added as an allowance.', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))

    try:
        amount = Decimal(amount_str)
    except (InvalidOperation, ValueError):
        flash('Invalid amount.', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))
    if amount <= 0:
        flash('Amount must be positive.', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))

    # Tax treatment and the exempt cap come from the catalog row. The route
    # used to hardcode `transport -> min(2200, 25% of basic)` and
    # `hardship -> partial`; both now live in catalog.COMPANY_TEMPLATE_ITEMS.
    tax_treatment = item.tax_treatment

    assignment = PayrollItemAssignment(
        company_id=_company_id(),
        employee_id=emp.id,
        pay_item_type_id=item.id,
        fixed_amount=amount,
        custom_label=None,
        is_active=True,
    )
    db.session.add(assignment)
    db.session.flush()

    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='allowance_added',
        details={
            'employee_id': emp.employee_id,
            'employee_name': emp.name,
            'item_key': item.key,
            'amount': str(amount),
            'tax_treatment': tax_treatment,
            'assignment_id': assignment.id,
        },
    )
    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())

    flash(f'{item.name_en} of ETB {amount:,.2f} added for {emp.name}.', 'success')
    return redirect(url_for('employees.employee_detail', emp_id=emp_id))


@employees_bp.route('/allowances/<int:allowance_id>/delete', methods=['POST'])
@role_required('owner', 'accountant')
def delete_allowance(allowance_id):
    """Delete an allowance record."""
    allowance = EmployeeAllowance.query.filter_by(id=allowance_id, company_id=_company_id()).first_or_404()
    emp_id = allowance.employee_id
    db.session.delete(allowance)
    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())
    flash('Allowance removed.', 'info')
    return redirect(url_for('employees.employee_detail', emp_id=emp_id))


# --- Employee pay-item assignments (catalog PR 5) ---


def _assignment_redirect(emp_id):
    return redirect(url_for('employees.employee_detail', emp_id=emp_id, _anchor='pay-items'))


def _employee_or_404(emp_id):
    return Employee.query.filter_by(id=emp_id, company_id=_company_id(), is_deleted=False).first_or_404()


def _assignment_or_404(emp, assignment_id):
    from payroll_engine.services import employee_assignments as ea

    a = ea.get_assignment(_company_id(), assignment_id)
    if a is None or a.employee_id != emp.id:
        from flask import abort

        abort(404)
    return a


def _assignment_done(message):
    from payroll_engine import trust_cache

    db.session.commit()
    trust_cache.invalidate_trust_cache(_company_id())
    flash(message, 'success')


@employees_bp.route('/employees/<int:emp_id>/pay-items', methods=['POST'])
@role_required('owner', 'accountant')
def add_assignment(emp_id):
    """Assign a company catalog item to an employee."""
    from payroll_engine.services import employee_assignments as ea

    emp = _employee_or_404(emp_id)
    try:
        item = ea.assignable_item(_company_id(), item_id=request.form.get('pay_item_type_id', type=int))
        a = ea.create_assignment(
            _company_id(),
            current_user.id,
            emp,
            item,
            mode=request.form.get('amount_type'),
            value=request.form.get('amount'),
            start=request.form.get('start_date'),
            end=request.form.get('end_date'),
            label=request.form.get('label'),
            reference=request.form.get('reference_number'),
            confirm_legacy=bool(request.form.get('confirm_legacy')),
        )
    except ea.AssignmentError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
        return _assignment_redirect(emp_id)
    _assignment_done(f'{a.custom_label or item.name_en} assigned to {emp.name}.')
    return _assignment_redirect(emp_id)


@employees_bp.route('/employees/<int:emp_id>/pay-items/<int:assignment_id>/edit', methods=['GET', 'POST'])
@role_required('owner', 'accountant')
def edit_assignment(emp_id, assignment_id):
    """Edit an assignment (in place if unused, from a date if used in approved payroll)."""
    from payroll_engine.services import employee_assignments as ea

    emp = _employee_or_404(emp_id)
    a = _assignment_or_404(emp, assignment_id)
    view = next((r for r in ea.employee_view(_company_id(), emp) if r.assignment.id == a.id), None)
    if view is None or view.managed:
        flash('This assignment is managed by the system and cannot be edited here.', 'warning')
        return _assignment_redirect(emp_id)

    def page(form, status=200):
        return (
            render_template(
                'employee_assignment_edit.html',
                employee=emp,
                row=view,
                form=form,
                modes=ea.MODES[view.item.classification],
                mode_labels=ea.MODE_LABELS,
            ),
            status,
        )

    if request.method == 'GET':
        return page({})
    form = {
        f: request.form.get(f, '') for f in ('amount_type', 'amount', 'start_date', 'end_date', 'label', 'change_from')
    }
    try:
        result = ea.update_assignment(
            _company_id(),
            current_user.id,
            a,
            mode=form['amount_type'] or None,
            value=form['amount'],
            start=form['start_date'] if not view.used else None,
            end=form['end_date'],
            label=form['label'],
            change_from=form['change_from'] or None,
        )
    except ea.AssignmentError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
        return page(form, 400)
    if result.id != a.id:
        _assignment_done(
            f'New amount for {view.label} starts {result.effective_date.isoformat()}; '
            f'the earlier assignment ends {a.end_date.isoformat()}.'
        )
    else:
        _assignment_done(f'{view.label} updated.')
    return _assignment_redirect(emp_id)


@employees_bp.route('/employees/<int:emp_id>/pay-items/<int:assignment_id>/end', methods=['POST'])
@role_required('owner', 'accountant')
def end_assignment(emp_id, assignment_id):
    """End-date an assignment."""
    from payroll_engine.services import employee_assignments as ea

    emp = _employee_or_404(emp_id)
    a = _assignment_or_404(emp, assignment_id)
    try:
        ea.end_assignment(_company_id(), current_user.id, a, request.form.get('end_date'))
    except ea.AssignmentError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
        return _assignment_redirect(emp_id)
    _assignment_done(f'{a.custom_label or a.item_type.name_en} ends {a.end_date.isoformat()}.')
    return _assignment_redirect(emp_id)


@employees_bp.route('/employees/<int:emp_id>/pay-items/<int:assignment_id>/delete', methods=['POST'])
@role_required('owner', 'accountant')
def delete_assignment(emp_id, assignment_id):
    """Delete an assignment that no approved payroll used."""
    from payroll_engine.services import employee_assignments as ea

    emp = _employee_or_404(emp_id)
    a = _assignment_or_404(emp, assignment_id)
    label = a.custom_label or a.item_type.name_en
    try:
        ea.delete_assignment(_company_id(), current_user.id, a)
    except ea.AssignmentError as exc:
        db.session.rollback()
        flash(str(exc), 'danger')
        return _assignment_redirect(emp_id)
    _assignment_done(f'{label} removed.')
    return _assignment_redirect(emp_id)


IMPORT_TEMPLATE_ROWS = (
    ('employee_id', 'item_key', 'amount', 'start_date', 'end_date', 'amount_type', 'label'),
    ('EMP001', 'transport', '1500.00', '2026-11-01', '', 'fixed', ''),
    ('EMP001', 'loan', '1000.00', '2026-11-01', '2027-04-30', 'fixed', 'Staff loan 2026'),
)


@employees_bp.route('/employees/pay-items/import/template.csv')
@role_required('owner', 'accountant')
def assignment_import_template():
    out = io.StringIO()
    csv.writer(out).writerows(IMPORT_TEMPLATE_ROWS)
    return send_file(
        io.BytesIO(out.getvalue().encode('utf-8-sig')),
        mimetype='text/csv',
        as_attachment=True,
        download_name='pay_item_assignments_template.csv',
    )


@employees_bp.route('/employees/pay-items/import', methods=['GET', 'POST'])
@role_required('owner', 'accountant')
@limiter.limit('20 per minute', methods=['POST'])
def import_assignments():
    """Bulk import of assignments: upload -> dry-run preview -> confirm (all or nothing)."""
    import json

    from payroll_engine.services import assignment_import as ai

    company_id = _company_id()
    _ensure_catalog(company_id)
    items = [i for i in company_pay_items() if i.classification in ('earning', 'deduction')]

    def page(plan=None, payload=None, status=200, confirm_legacy=False):
        return (
            render_template(
                'employee_assignment_import.html',
                plan=plan,
                payload=payload,
                items=items,
                columns=ai.COLUMNS,
                confirm_legacy=confirm_legacy,
                max_rows=ai.MAX_ROWS,
            ),
            status,
        )

    if request.method == 'GET':
        return page()

    confirm_legacy = bool(request.form.get('confirm_legacy'))
    try:
        if request.form.get('action') == 'apply':
            rows = ai.rows_from_payload(json.loads(request.form.get('payload') or '[]'))
            headers = list(ai.COLUMNS)
        else:
            upload = request.files.get('file')
            if upload is None or not upload.filename:
                raise ai.ImportFileError('Choose a .csv or .xlsx file to upload.')
            headers, rows = ai.read_rows(upload)
    except (ai.ImportFileError, ValueError) as exc:
        flash(str(exc), 'danger')
        return page(status=400)

    payload = json.dumps(ai.rows_to_payload(rows), ensure_ascii=False)
    if request.form.get('action') != 'apply':
        plan = ai.plan_import(company_id, headers, rows, confirm_legacy=confirm_legacy)
        db.session.rollback()
        return page(plan, payload, confirm_legacy=confirm_legacy)

    try:
        plan = ai.apply_import(company_id, current_user.id, headers, rows, confirm_legacy=confirm_legacy)
    except Exception:
        db.session.rollback()
        raise
    if not plan.can_apply:
        db.session.rollback()
        flash('Nothing was imported. Fix the rows marked below and upload again.', 'danger')
        return page(plan, payload, status=400, confirm_legacy=confirm_legacy)
    counts = plan.counts
    create_audit_log(
        company_id=company_id,
        user_id=current_user.id,
        action='pay_item_assignments_imported',
        details={'created': counts['create'], 'updated': counts['update'], 'unchanged': counts['unchanged']},
    )
    _assignment_done(
        f'Import finished: {counts["create"]} added, {counts["update"]} updated, {counts["unchanged"]} unchanged.'
    )
    return redirect(url_for('employees.list_employees'))


# --- Employee Deductions ---


@employees_bp.route('/employees/<int:emp_id>/deductions/add', methods=['POST'])
@role_required('owner', 'accountant')
def add_deduction(emp_id):
    """Add a flexible deduction to an employee."""
    from datetime import datetime as dt
    from decimal import Decimal, InvalidOperation

    emp = Employee.query.filter_by(id=emp_id, company_id=_company_id(), is_deleted=False).first_or_404()

    deduction_type = request.form.get('deduction_type', '').strip()
    label = request.form.get('label', '').strip()
    amount_mode = request.form.get('amount_mode', 'fixed').strip()
    amount_str = request.form.get('amount', '0').strip()
    tracking_mode = request.form.get('tracking_mode', 'declining').strip()
    total_str = request.form.get('total_to_recover', '').strip()
    start_date_str = request.form.get('start_date', '').strip()
    end_date_str = request.form.get('end_date', '').strip()
    reference_number = request.form.get('reference_number', '').strip() or None

    # Validate against the COMPANY CATALOG, not EmployeeDeduction.DEDUCTION_TYPES.
    item = assert_assignable_item(deduction_type)
    if item is None:
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))
    if item.classification != PayItemClassification.DEDUCTION:
        flash(f'"{item.name_en}" is not a deduction and cannot be added as a deduction.', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))
    if not label:
        flash('Label is required (e.g. "MoE Batch 2024-07").', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))
    if amount_mode not in ('fixed', 'percentage'):
        flash('Invalid amount mode.', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))
    if tracking_mode not in ('declining', 'date_bounded'):
        flash('Invalid tracking mode.', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))

    try:
        amount = Decimal(amount_str)
    except (InvalidOperation, ValueError):
        flash('Invalid amount.', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))
    if amount <= 0:
        flash('Amount must be positive.', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))
    if amount_mode == 'percentage' and amount > 100:
        flash('Percentage cannot exceed 100%.', 'danger')
        return redirect(url_for('employees.employee_detail', emp_id=emp_id))

    # Parse dates
    start_date = None
    if start_date_str:
        try:
            start_date = dt.strptime(start_date_str, '%Y-%m-%d').date()
        except ValueError:
            flash('Invalid start date. Use YYYY-MM-DD.', 'danger')
            return redirect(url_for('employees.employee_detail', emp_id=emp_id))
    else:
        start_date = date.today()

    end_date = None
    if end_date_str:
        try:
            end_date = dt.strptime(end_date_str, '%Y-%m-%d').date()
        except ValueError:
            flash('Invalid end date. Use YYYY-MM-DD.', 'danger')
            return redirect(url_for('employees.employee_detail', emp_id=emp_id))

    # Parse total to recover (for declining mode)
    total_to_recover = None
    remaining_balance = None
    if tracking_mode == 'declining' and total_str:
        try:
            total_to_recover = Decimal(total_str)
        except (InvalidOperation, ValueError):
            flash('Invalid total to recover.', 'danger')
            return redirect(url_for('employees.employee_detail', emp_id=emp_id))
        if total_to_recover <= 0:
            flash('Total to recover must be positive.', 'danger')
            return redirect(url_for('employees.employee_detail', emp_id=emp_id))
        remaining_balance = total_to_recover

    # Handle document upload
    document_path = None
    _ALLOWED_EXTENSIONS = {'.pdf', '.jpg', '.jpeg', '.png', '.tiff', '.tif', '.doc', '.docx'}
    _ALLOWED_MIME_PREFIXES = {b'%PDF', b'\xff\xd8\xff', b'\x89PNG', b'RIFF', b'\xd0\xcf\x11\xe0'}
    if 'document' in request.files:
        file = request.files['document']
        if file.filename:
            from werkzeug.utils import secure_filename

            ext = os.path.splitext(file.filename)[1].lower()
            if ext not in _ALLOWED_EXTENSIONS:
                flash(f'File type "{ext}" is not allowed. Accepted: {", ".join(sorted(_ALLOWED_EXTENSIONS))}', 'danger')
                return redirect(url_for('employees.employee_detail', emp_id=emp_id))
            mime_sniff = file.read(4)
            file.seek(0)
            if mime_sniff and not any(mime_sniff.startswith(p) for p in _ALLOWED_MIME_PREFIXES):
                flash('File content does not match an accepted document type.', 'danger')
                return redirect(url_for('employees.employee_detail', emp_id=emp_id))
            filename = secure_filename(file.filename)
            filename = f'deduction_{uuid.uuid4().hex[:8]}_{filename}'
            upload_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], 'deductions')
            os.makedirs(upload_dir, exist_ok=True)
            document_path = os.path.join(upload_dir, filename)
            file.save(document_path)

    # Legal ceiling, read from the catalog row (was hardcoded to
    # `deduction_type == 'court_order' and amount > 50`).
    max_pct = item.max_percent_of_net
    if amount_mode == 'percentage' and max_pct is not None and amount > Decimal(max_pct):
        flash(
            f'Warning: {item.name_en} is {amount}% of net pay. '
            f'The catalog ceiling for this item is {max_pct}% '
            f'({item.regulation_reference or "see pay item settings"}).',
            'warning',
        )

    assignment = PayrollItemAssignment(
        company_id=_company_id(),
        employee_id=emp.id,
        pay_item_type_id=item.id,
        fixed_amount=amount if amount_mode == 'fixed' else None,
        percent_of_net=amount if amount_mode == 'percentage' else None,
        custom_label=label,
        reference_number=reference_number,
        document_path=document_path,
        tracking_mode=tracking_mode,
        total_to_recover=total_to_recover,
        remaining_balance=remaining_balance,
        effective_date=start_date,
        end_date=end_date,
        is_active=True,
    )
    db.session.add(assignment)
    db.session.flush()

    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='deduction_created',
        details={
            'employee_id': emp.employee_id,
            'employee_name': emp.name,
            'item_key': item.key,
            'label': label,
            'amount': str(amount),
            'amount_mode': amount_mode,
            'tracking_mode': tracking_mode,
            'reference_number': reference_number,
            'assignment_id': assignment.id,
        },
    )
    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())

    flash(f'Deduction "{label}" added for {emp.name}.', 'success')
    return redirect(url_for('employees.employee_detail', emp_id=emp_id))


@employees_bp.route('/deductions/<int:ded_id>/stop', methods=['POST'])
@role_required('owner', 'accountant')
def stop_deduction(ded_id):
    """Stop (deactivate) a deduction."""
    ded = EmployeeDeduction.query.filter_by(id=ded_id, company_id=_company_id()).first_or_404()
    reason = request.form.get('reason', '').strip() or 'Manually stopped'
    ded.is_active = False
    ded.stopped_reason = reason
    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='deduction_stopped',
        details={
            'deduction_id': ded.id,
            'employee_id': ded.employee_id,
            'deduction_type': ded.deduction_type,
            'label': ded.label,
            'reason': reason,
        },
    )
    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())
    flash(f'Deduction "{ded.label}" stopped.', 'info')
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': True, 'message': f'Deduction "{ded.label}" stopped.', 'deduction_id': ded.id})
    return redirect(url_for('employees.employee_detail', emp_id=ded.employee_id))


def _parse_written_consent_form():
    """Validate shared written-consent fields for legacy and assignment deductions."""
    recorded = request.form.get('written_consent_recorded') == 'on'
    consent_date = None
    consent_reference = None
    consent_amount = None

    if recorded:
        date_text = request.form.get('written_consent_date', '').strip()
        if date_text:
            try:
                consent_date = datetime.strptime(date_text, '%Y-%m-%d').date()
            except ValueError:
                flash('Invalid written-consent date. Use YYYY-MM-DD.', 'danger')
                return None

        consent_reference = request.form.get('written_consent_reference', '').strip() or None
        if consent_reference and len(consent_reference) > 200:
            flash('Written-consent reference must be 200 characters or fewer.', 'danger')
            return None

        amount_text = request.form.get('written_consent_amount', '').strip()
        if amount_text:
            try:
                consent_amount = Decimal(amount_text)
            except InvalidOperation:
                flash('Written-consent amount must be a number.', 'danger')
                return None
            if (
                not consent_amount.is_finite()
                or consent_amount < 0
                or consent_amount > Decimal('9999999999.99')
                or consent_amount != consent_amount.quantize(Decimal('0.01'))
            ):
                flash(
                    'Written-consent amount must be between 0 and 9,999,999,999.99 with at most 2 decimals.', 'danger'
                )
                return None
    return {
        'recorded': recorded,
        'date': consent_date,
        'reference': consent_reference,
        'amount': consent_amount,
    }


def _written_consent_snapshot(deduction):
    return {
        'recorded': deduction.written_consent_recorded,
        'date': deduction.written_consent_date.isoformat() if deduction.written_consent_date else None,
        'reference': deduction.written_consent_reference,
        'amount': str(deduction.written_consent_amount) if deduction.written_consent_amount is not None else None,
        'recorded_by': deduction.written_consent_recorded_by,
    }


def _apply_written_consent(deduction, consent):
    deduction.written_consent_recorded = consent['recorded']
    deduction.written_consent_date = consent['date']
    deduction.written_consent_reference = consent['reference']
    deduction.written_consent_amount = consent['amount']
    deduction.written_consent_recorded_by = current_user.id if consent['recorded'] else None


@employees_bp.route('/deductions/<int:ded_id>/consent', methods=['POST'])
@role_required('owner', 'accountant')
def update_deduction_consent(ded_id):
    """Record or update written consent for settlement recovery."""
    ded = EmployeeDeduction.query.filter_by(id=ded_id, company_id=_company_id()).first_or_404()
    consent = _parse_written_consent_form()
    if consent is None:
        return redirect(url_for('employees.employee_detail', emp_id=ded.employee_id))

    previous = _written_consent_snapshot(ded)
    _apply_written_consent(ded, consent)
    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='deduction_written_consent_updated',
        details={
            'deduction_id': ded.id,
            'employee_id': ded.employee_id,
            'previous': previous,
            'current': _written_consent_snapshot(ded),
        },
    )
    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())
    flash('Written-consent record updated.', 'success')
    return redirect(url_for('employees.employee_detail', emp_id=ded.employee_id))


@employees_bp.route('/assignments/<int:assignment_id>/deduction-consent', methods=['POST'])
@role_required('owner', 'accountant')
def update_assignment_deduction_consent(assignment_id):
    """Record or update written consent for an assigned deduction."""
    assignment = (
        PayrollItemAssignment.query.join(PayItemType, PayrollItemAssignment.pay_item_type_id == PayItemType.id)
        .filter(
            PayrollItemAssignment.id == assignment_id,
            PayrollItemAssignment.company_id == _company_id(),
            PayItemType.classification == PayItemClassification.DEDUCTION,
        )
        .first_or_404()
    )
    consent = _parse_written_consent_form()
    if consent is None:
        return redirect(url_for('employees.employee_detail', emp_id=assignment.employee_id))

    previous = _written_consent_snapshot(assignment)
    _apply_written_consent(assignment, consent)
    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='assignment_deduction_written_consent_updated',
        details={
            'assignment_id': assignment.id,
            'employee_id': assignment.employee_id,
            'previous': previous,
            'current': _written_consent_snapshot(assignment),
        },
    )
    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())
    flash('Written-consent record updated.', 'success')
    return redirect(url_for('employees.employee_detail', emp_id=assignment.employee_id))


@employees_bp.route('/deductions/<int:ded_id>/delete', methods=['POST'])
@role_required('owner')
def delete_deduction(ded_id):
    """Delete a deduction (owner only). Use stop for audit trail."""
    ded = EmployeeDeduction.query.filter_by(id=ded_id, company_id=_company_id()).first_or_404()
    emp_id = ded.employee_id
    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='deduction_deleted',
        details={
            'deduction_id': ded.id,
            'employee_id': emp_id,
            'label': ded.label,
            'deduction_type': ded.deduction_type,
        },
    )
    db.session.delete(ded)
    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())
    flash(f'Deduction "{ded.label}" deleted.', 'warning')
    return redirect(url_for('employees.employee_detail', emp_id=emp_id))


@employees_bp.route('/employees/<int:emp_id>/deactivate', methods=['POST'])
@role_required('owner')
def deactivate_employee(emp_id):
    """Soft-delete an employee (deactivate). Preserves payroll history."""
    emp = Employee.query.filter_by(id=emp_id, company_id=_company_id(), is_deleted=False).first_or_404()
    emp.is_deleted = True
    emp.deleted_at = datetime.now(UTC).replace(tzinfo=None)
    emp.deleted_by = current_user.id
    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='employee_deactivated',
        details={'employee_id': emp.employee_id, 'name': emp.name},
    )
    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(
            {
                'success': True,
                'message': f'{emp.name} has been deactivated. Payroll history preserved.',
                'employee_id': emp.id,
            }
        )
    flash(f'{emp.name} has been deactivated. Payroll history preserved.', 'info')
    return redirect(url_for('employees.list_employees'))


@employees_bp.route('/employees/<int:emp_id>/reactivate', methods=['POST'])
@role_required('owner')
def reactivate_employee(emp_id):
    """Reactivate a soft-deleted employee."""
    emp = Employee.query.filter_by(id=emp_id, company_id=_company_id(), is_deleted=True).first_or_404()
    emp.is_deleted = False
    emp.deleted_at = None
    emp.deleted_by = None
    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='employee_reactivated',
        details={'employee_id': emp.employee_id, 'name': emp.name},
    )
    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())
    flash(f'{emp.name} has been reactivated.', 'success')
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify({'success': True, 'message': f'{emp.name} has been reactivated.', 'employee_id': emp.id})
    return redirect(url_for('employees.list_employees'))


@employees_bp.route('/employees/<int:emp_id>/terminate', methods=['GET', 'POST'])
@role_required('owner', 'accountant')
def terminate_employee(emp_id):
    """Terminate an employee with severance calculation and final settlement."""
    from payroll_engine.services.settlement_service import (
        LeaveRuleNotConfirmedError,
        NegativeSettlementConfirmationError,
        SettlementDeductionChangedError,
        calculate_settlement,
        create_settlement_record,
    )
    from payroll_engine.severance import TerminationReason

    emp = Employee.query.filter_by(id=emp_id, company_id=_company_id(), is_deleted=False).first_or_404()

    if request.method == 'POST':
        reason = request.form.get('termination_reason', '').strip()
        password = request.form.get('password', '').strip()
        end_date_str = request.form.get('end_date', '').strip()
        # 'preview' computes the settlement without saving or terminating
        # (no password needed); anything else finalizes.
        is_preview = request.form.get('action', '').strip() == 'preview'

        if reason not in TerminationReason.ALL:
            flash('Invalid termination reason.', 'danger')
            return redirect(url_for('employees.terminate_employee', emp_id=emp.id))

        if not is_preview and (not password or not current_user.check_password(password)):
            flash('Incorrect password. Termination cancelled.', 'danger')
            return redirect(url_for('employees.terminate_employee', emp_id=emp.id))

        from datetime import datetime as dt

        end_date = date.today()
        if end_date_str:
            try:
                end_date = dt.strptime(end_date_str, '%Y-%m-%d').date()
            except ValueError:
                flash('Invalid date format.', 'danger')
                return redirect(url_for('employees.terminate_employee', emp_id=emp.id))

        # Optional manual inputs: unused leave days and pay in lieu of notice.
        from decimal import Decimal, InvalidOperation

        def _optional_decimal(field, label, max_value):
            raw = request.form.get(field, '').strip().replace(',', '')
            if not raw:
                return None, None
            try:
                value = Decimal(raw)
            except InvalidOperation:
                return None, f'{label} must be a number.'
            if not value.is_finite() or value < 0 or value > max_value or value != value.quantize(Decimal('0.01')):
                return None, f'{label} must be between 0 and {max_value:,} with at most 2 decimals.'
            return value, None

        unused_leave_days, err = _optional_decimal('unused_leave_days', 'Unused leave days', Decimal('365'))
        if err is None:
            notice_pay, err = _optional_decimal('notice_pay', 'Notice pay', Decimal('9999999999.99'))
        if err:
            flash(err, 'danger')
            return redirect(url_for('employees.terminate_employee', emp_id=emp.id))

        confirm_negative_net = request.form.get('confirm_negative_net', '').strip()
        confirmed_negative_net = request.form.get('confirmed_negative_net', '').strip()
        form_values = {
            'termination_reason': reason,
            'end_date': end_date.isoformat(),
            'unused_leave_days': '' if unused_leave_days is None else str(unused_leave_days),
            'notice_pay': '' if notice_pay is None else str(notice_pay),
            'confirm_negative_net': confirm_negative_net,
            'confirmed_negative_net': confirmed_negative_net,
        }
        # Owner decision 2026-11-15 (docs/policy_decisions_2026-11-15.md, Q1=A):
        # a settlement whose pending deductions exceed its earnings records a
        # negative net final payment. Nothing is finalized until the user
        # explicitly confirms the recovery; the confirmation is audited.
        if not is_preview:
            precheck = calculate_settlement(
                emp,
                reason,
                end_date,
                _company_id(),
                db.session,
                unused_leave_days=unused_leave_days,
                notice_pay=notice_pay,
            )
            if precheck['net_final_payment'] < 0:
                try:
                    from decimal import Decimal as _Decimal

                    confirmed_amount = _Decimal(confirmed_negative_net).quantize(Decimal('0.01'))
                except Exception:
                    confirmed_amount = None
                confirmation_valid = confirm_negative_net == 'on' and confirmed_amount == precheck[
                    'net_final_payment'
                ].quantize(Decimal('0.01'))
                if not confirmation_valid:
                    message = (
                        f'This settlement pays a NEGATIVE final amount of ETB '
                        f'{precheck["net_final_payment"]:,.2f} because pending deductions exceed the final pay. '
                        'The employee has not been terminated and nothing was saved. '
                        'Tick the confirmation below to continue.'
                    )
                    return _render_terminate_form(
                        emp, preview=precheck, form_values=form_values, block_message=message, status=409
                    )
        if is_preview:
            preview = calculate_settlement(
                emp,
                reason,
                end_date,
                _company_id(),
                db.session,
                unused_leave_days=unused_leave_days,
                notice_pay=notice_pay,
            )
            return _render_terminate_form(emp, preview=preview, form_values=form_values)

        # Create settlement using service. Blocked (nothing saved, employee
        # stays active) when leave encashment > 0 and the company has not
        # confirmed its leave-pay basis and divisor.
        try:
            settlement = create_settlement_record(
                employee=emp,
                termination_reason=reason,
                end_date=end_date,
                company_id=_company_id(),
                created_by=current_user.id,
                db_session=db.session,
                unused_leave_days=unused_leave_days,
                notice_pay=notice_pay,
                confirm_negative_net=confirm_negative_net == 'on',
                confirmed_negative_net=confirmed_negative_net,
            )
        except NegativeSettlementConfirmationError as exc:
            db.session.rollback()
            preview = calculate_settlement(
                emp,
                reason,
                end_date,
                _company_id(),
                db.session,
                unused_leave_days=unused_leave_days,
                notice_pay=notice_pay,
            )
            preview = dict(preview)
            preview['net_final_payment'] = exc.amount
            return _render_terminate_form(
                emp, preview=preview, form_values=form_values, block_message=str(exc), status=409
            )
        except LeaveRuleNotConfirmedError as exc:
            db.session.rollback()
            preview = calculate_settlement(
                emp,
                reason,
                end_date,
                _company_id(),
                db.session,
                unused_leave_days=unused_leave_days,
                notice_pay=notice_pay,
            )
            return _render_terminate_form(
                emp, preview=preview, form_values=form_values, block_message=str(exc), status=409
            )
        except SettlementDeductionChangedError as exc:
            db.session.rollback()
            preview = calculate_settlement(
                emp,
                reason,
                end_date,
                _company_id(),
                db.session,
                unused_leave_days=unused_leave_days,
                notice_pay=notice_pay,
            )
            return _render_terminate_form(
                emp, preview=preview, form_values=form_values, block_message=str(exc), status=409
            )

        # Soft-delete the employee
        emp.is_deleted = True
        emp.deleted_at = datetime.now(UTC).replace(tzinfo=None)
        emp.deleted_by = current_user.id

        # Deactivate all pending deductions
        from payroll_engine.models import EmployeeDeduction

        active_deductions = EmployeeDeduction.query.filter_by(
            employee_id=emp.id, company_id=_company_id(), is_active=True
        ).all()
        for ded in active_deductions:
            ded.is_active = False
            ded.stopped_reason = f'Employee terminated ({reason})'

        # Audit log
        create_audit_log(
            company_id=_company_id(),
            user_id=current_user.id,
            action='employee_terminated',
            details={
                'employee_id': emp.employee_id,
                'name': emp.name,
                'reason': reason,
                'end_date': end_date.isoformat(),
                'years_of_service': str(settlement.years_of_service),
                'severance_eligible': settlement.severance_pay > 0,
                'severance_amount': str(settlement.severance_pay),
                'settlement_id': settlement.id,
                'notice_pay': str(settlement.notice_pay),
                'leave_encashment': str(settlement.leave_encashment),
                'unused_leave_days': (settlement.calculation_details or {}).get('leave', {}).get('unused_days'),
                'leave_days_source': (settlement.calculation_details or {}).get('leave', {}).get('source'),
                'taxable_income': str(settlement.taxable_income),
                'income_tax': str(settlement.tax_on_salary),
                'net_final_payment': str(settlement.net_final_payment),
                'negative_net_confirmed': (settlement.calculation_details or {}).get('negative_net_confirmed') is True,
            },
        )
        db.session.commit()
        from payroll_engine import trust_cache

        trust_cache.invalidate_trust_cache(_company_id())

        flash(
            f'{emp.name} terminated. Final settlement: ETB {settlement.net_final_payment:,.2f} '
            f'(Outstanding: {settlement.outstanding_salary:,.2f} + Severance: {settlement.severance_pay:,.2f} + '
            f'Notice: {settlement.notice_pay:,.2f} + Leave: {settlement.leave_encashment:,.2f} '
            f'- Deductions incl. tax: {settlement.total_deductions:,.2f}).',
            'warning',
        )
        for warning in (settlement.calculation_details or {}).get('warnings', []):
            flash(warning, 'warning')
        return redirect(url_for('employees.settlement_detail', settlement_id=settlement.id))

    # GET: show termination form with severance preview
    return _render_terminate_form(emp)


def _render_terminate_form(emp, preview=None, form_values=None, block_message=None, status=200):
    """Termination form with severance previews, an optional settlement
    preview (not saved) and an optional finalize-block message."""
    from payroll_engine.services.settlement_service import company_leave_rule_confirmation, recorded_unused_leave_days
    from payroll_engine.severance import TerminationReason, calculate_severance

    today = date.today()
    start = emp.start_date or (emp.created_at.date() if emp.created_at else today)

    previews = {}
    for r in TerminationReason.ALL:
        result = calculate_severance(emp.basic_salary, start, today, r)
        previews[r] = result

    return (
        render_template(
            'terminate_employee.html',
            employee=emp,
            start_date=start,
            today=today,
            previews=previews,
            termination_reasons=TerminationReason.ALL,
            recorded_leave_days=recorded_unused_leave_days(emp, today, _company_id(), db.session),
            leave_rule_confirmed=company_leave_rule_confirmation(_company_id(), db.session)['confirmed'],
            settlement_preview=preview,
            form_values=form_values or {},
            block_message=block_message,
        ),
        status,
    )


@employees_bp.route('/settlements/<int:settlement_id>')
@role_required('owner', 'accountant')
def settlement_detail(settlement_id):
    """Show final settlement details."""
    settlement = FinalSettlement.query.filter_by(id=settlement_id, company_id=_company_id()).first_or_404()
    return render_template(
        'settlement_detail.html', settlement=settlement, employee=settlement.employee, year=date.today().year
    )


# --- Leave Management ---


@employees_bp.route('/employees/<int:emp_id>/leave')
@role_required('owner', 'accountant')
def employee_leave_balance(emp_id):
    """Show leave balances for an employee."""
    from payroll_engine.leave import LeaveType, calculate_leave_balance

    emp = Employee.query.filter_by(id=emp_id, company_id=_company_id(), is_deleted=False).first_or_404()

    year = request.args.get('year', date.today().year, type=int)

    # Calculate balances for all leave types
    balances = {}
    for leave_type in [LeaveType.ANNUAL, LeaveType.SICK, LeaveType.MATERNITY, LeaveType.PATERNITY, LeaveType.SPECIAL]:
        # Get actual taken days from Leave records
        taken = (
            db.session.query(db.func.sum(Leave.days_requested))
            .filter(
                Leave.employee_id == emp.id,
                Leave.leave_type == leave_type,
                Leave.status == 'approved',
                db.extract('year', Leave.start_date) == year,
            )
            .scalar()
            or 0
        )

        balances[leave_type] = calculate_leave_balance(
            employee_start_date=emp.start_date or emp.created_at.date(),
            leave_type=leave_type,
            leave_taken=taken,
            year=year,
        )

    # Get leave history
    leaves = (
        Leave.query.filter_by(employee_id=emp.id, company_id=_company_id())
        .order_by(Leave.applied_at.desc())
        .limit(20)
        .all()
    )

    return render_template(
        'employee_leave.html', employee=emp, balances=balances, leaves=leaves, year=year, current_year=date.today().year
    )


@employees_bp.route('/employees/<int:emp_id>/leave/request', methods=['POST'])
@role_required('owner', 'accountant')
def request_leave(emp_id):
    """Request leave for an employee."""
    from datetime import datetime as dt

    from payroll_engine.leave import calculate_leave_balance, validate_leave_request

    emp = Employee.query.filter_by(id=emp_id, company_id=_company_id(), is_deleted=False).first_or_404()

    leave_type = request.form.get('leave_type', '').strip()
    start_date_str = request.form.get('start_date', '').strip()
    end_date_str = request.form.get('end_date', '').strip()
    reason = request.form.get('reason', '').strip() or None

    # Validate dates
    try:
        start_date = dt.strptime(start_date_str, '%Y-%m-%d').date()
        end_date = dt.strptime(end_date_str, '%Y-%m-%d').date()
    except ValueError:
        flash('Invalid date format. Use YYYY-MM-DD.', 'danger')
        return redirect(url_for('employees.employee_leave_balance', emp_id=emp_id))

    days_requested = (end_date - start_date).days + 1
    if days_requested <= 0:
        flash('End date must be after start date.', 'danger')
        return redirect(url_for('employees.employee_leave_balance', emp_id=emp_id))

    # Get current balance
    taken = (
        db.session.query(db.func.sum(Leave.days_requested))
        .filter(
            Leave.employee_id == emp.id,
            Leave.leave_type == leave_type,
            Leave.status == 'approved',
            db.extract('year', Leave.start_date) == date.today().year,
        )
        .scalar()
        or 0
    )

    balance = calculate_leave_balance(
        employee_start_date=emp.start_date or emp.created_at.date(),
        leave_type=leave_type,
        leave_taken=taken,
    )

    # Validate request
    validation = validate_leave_request(
        leave_type=leave_type,
        start_date=start_date,
        end_date=end_date,
        balance=balance,
        employee_name=emp.name,
    )

    if not validation['valid']:
        for error in validation['errors']:
            flash(error, 'danger')
        return redirect(url_for('employees.employee_leave_balance', emp_id=emp_id))

    for warning in validation.get('warnings', []):
        flash(warning, 'warning')

    # Create leave request
    leave = Leave(
        company_id=_company_id(),
        employee_id=emp.id,
        leave_type=leave_type,
        start_date=start_date,
        end_date=end_date,
        days_requested=days_requested,
        reason=reason,
        status='pending',
    )
    db.session.add(leave)

    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='leave_requested',
        details={
            'employee_id': emp.employee_id,
            'leave_type': leave_type,
            'start_date': start_date.isoformat(),
            'end_date': end_date.isoformat(),
            'days': days_requested,
        },
    )
    db.session.commit()

    flash(f'Leave request submitted: {days_requested} days of {leave_type} leave.', 'success')
    return redirect(url_for('employees.employee_leave_balance', emp_id=emp_id))


@employees_bp.route('/leave/<int:leave_id>/approve', methods=['POST'])
@role_required('owner', 'accountant')
def approve_leave(leave_id):
    """Approve a leave request."""
    leave = Leave.query.filter_by(id=leave_id, company_id=_company_id()).first_or_404()

    if leave.status != 'pending':
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'error': 'This leave request is not pending.'}), 400
        flash('This leave request is not pending.', 'danger')
        return redirect(url_for('employees.employee_leave_balance', emp_id=leave.employee_id))

    leave.status = 'approved'
    leave.approved_by = current_user.id
    leave.approved_at = datetime.now(UTC).replace(tzinfo=None)

    # Update leave balance
    balance = LeaveBalance.query.filter_by(
        company_id=_company_id(),
        employee_id=leave.employee_id,
        leave_type=leave.leave_type,
        year=date.today().year,
    ).first()

    if not balance:
        balance = LeaveBalance(
            company_id=_company_id(),
            employee_id=leave.employee_id,
            leave_type=leave.leave_type,
            year=date.today().year,
        )
        db.session.add(balance)

    balance.taken = (balance.taken or 0) + leave.days_requested

    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='leave_approved',
        details={
            'leave_id': leave.id,
            'employee_id': leave.employee_id,
            'leave_type': leave.leave_type,
            'days': leave.days_requested,
        },
    )
    create_notification(
        company_id=_company_id(),
        user_id=current_user.id,
        message=f'Leave approved: {leave.days_requested} days of {leave.leave_type} leave for employee #{leave.employee_id}.',
        type='success',
        link=f'/employees/{leave.employee_id}/leave',
    )
    db.session.commit()

    # Send WhatsApp notification to employee
    try:
        from payroll_engine.notifications import notify_leave_decision

        notify_leave_decision(leave, 'approved', current_user.phone or current_user.email)
    except Exception:
        pass  # Don't fail approval if notification fails

    # Fire webhook
    try:
        from payroll_engine.webhooks import fire_webhook

        fire_webhook(
            _company_id(),
            'leave.approved',
            {
                'leave_id': leave.id,
                'employee_id': leave.employee_id,
                'leave_type': leave.leave_type,
                'days': leave.days_requested,
                'start_date': str(leave.start_date),
                'end_date': str(leave.end_date),
                'approved_by': current_user.id,
            },
        )
    except Exception:
        pass

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(
            {
                'success': True,
                'message': f'Leave approved: {leave.days_requested} days of {leave.leave_type} leave.',
                'leave_id': leave.id,
                'status': 'approved',
            }
        )
    flash(f'Leave approved: {leave.days_requested} days of {leave.leave_type} leave.', 'success')
    return redirect(url_for('employees.employee_leave_balance', emp_id=leave.employee_id))


@employees_bp.route('/leave/<int:leave_id>/reject', methods=['POST'])
@role_required('owner', 'accountant')
def reject_leave(leave_id):
    """Reject a leave request."""
    leave = Leave.query.filter_by(id=leave_id, company_id=_company_id()).first_or_404()

    if leave.status != 'pending':
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'error': 'This leave request is not pending.'}), 400
        flash('This leave request is not pending.', 'danger')
        return redirect(url_for('employees.employee_leave_balance', emp_id=leave.employee_id))

    # Accept reason from form or JSON body
    if request.is_json:
        reason = (request.get_json() or {}).get('reason', '').strip()
    else:
        reason = request.form.get('reason', '').strip()
    if not reason:
        if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
            return jsonify({'success': False, 'error': 'Please provide a reason for rejection.'}), 400
        flash('Please provide a reason for rejection.', 'danger')
        return redirect(url_for('employees.employee_leave_balance', emp_id=leave.employee_id))

    leave.status = 'rejected'
    leave.rejection_reason = reason

    create_audit_log(
        company_id=_company_id(),
        user_id=current_user.id,
        action='leave_rejected',
        details={
            'leave_id': leave.id,
            'employee_id': leave.employee_id,
            'reason': reason,
        },
    )
    create_notification(
        company_id=_company_id(),
        user_id=current_user.id,
        message=f'Leave request rejected for employee #{leave.employee_id}: {reason}',
        type='warning',
        link=f'/employees/{leave.employee_id}/leave',
    )
    db.session.commit()

    # Send WhatsApp notification to employee
    try:
        from payroll_engine.notifications import notify_leave_decision

        notify_leave_decision(leave, 'rejected', current_user.phone or current_user.email)
    except Exception:
        pass

    # Fire webhook
    try:
        from payroll_engine.webhooks import fire_webhook

        fire_webhook(
            _company_id(),
            'leave.rejected',
            {
                'leave_id': leave.id,
                'employee_id': leave.employee_id,
                'leave_type': leave.leave_type,
                'days': leave.days_requested,
                'reason': reason,
                'rejected_by': current_user.id,
            },
        )
    except Exception:
        pass

    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(
            {
                'success': True,
                'message': 'Leave request rejected.',
                'leave_id': leave.id,
                'status': 'rejected',
            }
        )
    flash('Leave request rejected.', 'warning')
    return redirect(url_for('employees.employee_leave_balance', emp_id=leave.employee_id))


# --- Company-Wide Leave Management ---


@employees_bp.route('/leave')
@role_required('owner', 'accountant')
def leave_management():
    """Company-wide leave management page. Shows all leave requests."""
    status_filter = request.args.get('status', '').strip()
    type_filter = request.args.get('type', '').strip()

    from sqlalchemy.orm import joinedload as _joinedload

    query = Leave.query.options(_joinedload(Leave.employee)).filter(Leave.company_id == _company_id())

    if status_filter:
        query = query.filter(Leave.status == status_filter)
    if type_filter:
        query = query.filter(Leave.leave_type == type_filter)

    page = request.args.get('page', 1, type=int)
    pagination = query.order_by(Leave.applied_at.desc()).paginate(page=page, per_page=20, error_out=False)
    leaves = pagination.items

    # Summary counts
    pending_count = Leave.query.filter_by(company_id=_company_id(), status='pending').count()
    approved_this_month = Leave.query.filter(
        Leave.company_id == _company_id(),
        Leave.status == 'approved',
        Leave.start_date >= date.today().replace(day=1),
    ).count()

    return render_template(
        'leave_management.html',
        leaves=leaves,
        pagination=pagination,
        pending_count=pending_count,
        approved_this_month=approved_this_month,
        status_filter=status_filter,
        type_filter=type_filter,
        year=date.today().year,
    )


def _calculate_unpaid_leave_deduction(employee, company_id, pay_period_start, pay_period_end):
    """Calculate salary deduction for unpaid leave days in a pay period.

    For each approved unpaid leave day that overlaps with the pay period,
    deduct the daily rate from salary.

    Args:
        employee: Employee record
        company_id: Company ID
        pay_period_start: Start of pay period (date)
        pay_period_end: End of pay period (date)

    Returns:
        Decimal amount to deduct from salary
    """
    from decimal import Decimal

    from payroll_engine.leave import LeaveType

    # Get all approved unpaid leave that overlaps with the pay period
    unpaid_leaves = Leave.query.filter(
        Leave.company_id == company_id,
        Leave.employee_id == employee.id,
        Leave.leave_type == LeaveType.UNPAID,
        Leave.status == 'approved',
        Leave.start_date <= pay_period_end,
        Leave.end_date >= pay_period_start,
    ).all()

    if not unpaid_leaves:
        return Decimal('0')

    # Calculate overlapping days
    total_unpaid_days = 0
    for leave in unpaid_leaves:
        overlap_start = max(leave.start_date, pay_period_start)
        overlap_end = min(leave.end_date, pay_period_end)
        if overlap_start <= overlap_end:
            total_unpaid_days += (overlap_end - overlap_start).days + 1

    if total_unpaid_days <= 0:
        return Decimal('0')

    # Daily rate = monthly salary / 30
    monthly_salary = Decimal(str(employee.basic_salary)) + Decimal(str(employee.allowances))
    daily_rate = monthly_salary / Decimal('30')
    deduction = daily_rate * Decimal(str(total_unpaid_days))

    return deduction.quantize(Decimal('0.01'))


# --- Profile Change Request Management (Admin) ---


@employees_bp.route('/profile-changes')
@role_required('owner', 'accountant')
def profile_changes():
    """List all pending profile change requests."""
    from sqlalchemy.orm import joinedload as _joinedload

    from payroll_engine.models import ProfileChangeRequest

    status_filter = request.args.get('status', 'pending').strip()
    query = ProfileChangeRequest.query.options(
        _joinedload(ProfileChangeRequest.employee),
        _joinedload(ProfileChangeRequest.requester),
    ).filter(ProfileChangeRequest.company_id == _company_id())

    if status_filter:
        query = query.filter(ProfileChangeRequest.status == status_filter)

    page = request.args.get('page', 1, type=int)
    pagination = query.order_by(ProfileChangeRequest.created_at.desc()).paginate(
        page=page, per_page=20, error_out=False
    )
    changes = pagination.items

    pending_count = ProfileChangeRequest.query.filter_by(company_id=_company_id(), status='pending').count()

    return render_template(
        'profile_changes.html',
        changes=changes,
        pagination=pagination,
        pending_count=pending_count,
        status_filter=status_filter,
    )


@employees_bp.route('/profile-changes/<int:change_id>/approve', methods=['POST'])
@role_required('owner', 'accountant')
def approve_profile_change(change_id):
    """Approve a profile change request and apply the change."""
    from payroll_engine.models import ProfileChangeRequest
    from payroll_engine.shared import create_audit_log, create_notification

    change = ProfileChangeRequest.query.filter_by(id=change_id, company_id=_company_id()).first_or_404()

    if change.status != ProfileChangeRequest.STATUS_PENDING:
        flash('This request has already been reviewed.', 'warning')
        return redirect(url_for('employees.profile_changes'))

    # Apply the change to the employee
    emp = change.employee
    old_val = getattr(emp, change.field_name, None)
    setattr(emp, change.field_name, change.new_value)

    # Update request status
    change.status = ProfileChangeRequest.STATUS_APPROVED
    change.reviewed_by = current_user.id
    change.reviewed_at = datetime.now(UTC).replace(tzinfo=None)

    # Audit log
    create_audit_log(
        _company_id(),
        current_user.id,
        'profile_change_approved',
        {
            'employee_id': emp.id,
            'field': change.field_name,
            'old_value': str(old_val),
            'new_value': change.new_value,
            'change_request_id': change.id,
        },
    )

    # Notify employee
    if emp.user_id:
        create_notification(
            _company_id(),
            emp.user_id,
            f'Your {change.field_label} change has been approved.',
            type='success',
            link=url_for('portal.my_profile'),
        )

    db.session.commit()
    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_company_id())
    flash(f'Approved {change.field_label} change for {emp.name}.', 'success')
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(
            {
                'success': True,
                'message': f'Approved {change.field_label} change for {emp.name}.',
                'change_id': change.id,
                'status': 'approved',
            }
        )
    return redirect(url_for('employees.profile_changes'))


@employees_bp.route('/profile-changes/<int:change_id>/reject', methods=['POST'])
@role_required('owner', 'accountant')
def reject_profile_change(change_id):
    """Reject a profile change request."""
    from payroll_engine.models import ProfileChangeRequest
    from payroll_engine.shared import create_audit_log, create_notification

    change = ProfileChangeRequest.query.filter_by(id=change_id, company_id=_company_id()).first_or_404()

    if change.status != ProfileChangeRequest.STATUS_PENDING:
        flash('This request has already been reviewed.', 'warning')
        return redirect(url_for('employees.profile_changes'))

    reason = request.form.get('reason', '').strip() or None

    change.status = ProfileChangeRequest.STATUS_REJECTED
    change.rejection_reason = reason
    change.reviewed_by = current_user.id
    change.reviewed_at = datetime.now(UTC).replace(tzinfo=None)

    create_audit_log(
        _company_id(),
        current_user.id,
        'profile_change_rejected',
        {
            'employee_id': change.employee_id,
            'field': change.field_name,
            'new_value': change.new_value,
            'reason': reason,
            'change_request_id': change.id,
        },
    )

    emp = change.employee
    if emp.user_id:
        create_notification(
            _company_id(),
            emp.user_id,
            f'Your {change.field_label} change was rejected. {reason or ""}',
            type='danger',
            link=url_for('portal.my_profile'),
        )

    db.session.commit()
    flash(f'Rejected {change.field_label} change for {emp.name}.', 'info')
    if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
        return jsonify(
            {
                'success': True,
                'message': f'Rejected {change.field_label} change for {emp.name}.',
                'change_id': change.id,
                'status': 'rejected',
            }
        )
    return redirect(url_for('employees.profile_changes'))
