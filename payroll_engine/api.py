from decimal import Decimal, InvalidOperation
from functools import wraps

from flask import Blueprint, Response, current_app, jsonify, request
from flask import g as flask_g
from flask_login import current_user
from sqlalchemy.exc import IntegrityError

from . import db, limiter
from .change_summary import compute_change_summary
from .evidence import collect_evidence
from .exceptions import classify_exceptions
from .models import ApiKey, AuditLog, Company, Employee, PayrollRun, Payslip
from .narrative import generate_narrative
from .services.salary_changes import (
    SalaryChangeRefusedError,
    authorize_salary_change,
    record_salary_refusal,
    salary_amount,
    salary_values,
    stage_salary_change,
)

api = Blueprint('api', __name__)


@api.errorhandler(404)
def api_404(error):
    """Return JSON 404 instead of HTML for API endpoints."""
    return jsonify({'error': 'Not found'}), 404


@api.errorhandler(400)
def api_400(error):
    """Return JSON 400 instead of HTML for API endpoints."""
    return jsonify({'error': 'Bad request'}), 400


@api.errorhandler(422)
def api_422(error):
    """Return JSON 422 instead of HTML for API endpoints."""
    return jsonify({'error': 'Validation failed'}), 422


@api.after_request
def add_cache_headers(response):
    """Add Cache-Control headers to API responses.

    - Trust data (review, cockpit): private, max-age=300 (5 min, matches trust_cache TTL)
    - Mutations (POST/PUT/DELETE): no-store
    - Other GET: private, max-age=60
    """
    if request.method in ('POST', 'PUT', 'DELETE', 'PATCH'):
        response.headers['Cache-Control'] = 'no-store'
        return response

    # Trust data endpoints — cache for 5 minutes
    endpoint = request.endpoint or ''
    if 'review' in endpoint or 'cockpit' in endpoint or 'dashboard' in endpoint:
        response.headers['Cache-Control'] = 'private, max-age=300'
    else:
        response.headers['Cache-Control'] = 'private, max-age=60'

    return response


def _extract_bearer_token():
    """Extract Bearer token from Authorization header, or None."""
    auth = request.headers.get('Authorization', '')
    if auth.startswith('Bearer '):
        return auth[7:].strip()
    return None


def api_token_or_login_required(f):
    """Accept either a valid Bearer API token or a Flask-Login session.

    When a Bearer token is provided:
      - Look up the ApiKey, set flask_g._api_user / flask_g._api_company_id
    When no Bearer token:
      - Fall through to session cookie auth.
    """

    @wraps(f)
    def decorated(*args, **kwargs):
        token = _extract_bearer_token()
        if token:
            key, user = ApiKey.lookup(token)
            if not key:
                return jsonify({'error': 'Invalid or revoked API token'}), 401
            flask_g._api_user = user
            flask_g._api_company_id = key.company_id
            return f(*args, **kwargs)
        # No bearer token — require session login
        if not current_user.is_authenticated:
            return jsonify({'error': 'Authentication required. Use Bearer token or login.'}), 401
        return f(*args, **kwargs)

    return decorated


def _get_company_id():
    """Resolve company_id from API token or session.

    Returns the company_id int, or None if not set.
    Does NOT verify the company exists — use company_required for that.
    """
    if hasattr(flask_g, '_api_company_id'):
        return flask_g._api_company_id
    from flask import session as flask_session

    return flask_session.get('active_company_id', current_user.company_id if current_user.is_authenticated else None)


def _get_current_user():
    """Resolve current user from API token or session."""
    if hasattr(flask_g, '_api_user'):
        return flask_g._api_user
    return current_user


def _company_exists(company_id):
    """Check if a company exists in the database. Returns True/False."""
    if not company_id:
        return False
    return db.session.query(Company.id).filter_by(id=company_id).first() is not None


def _validate_employee_data(data, *, partial=False):
    """Validate employee data dict. Returns list of error messages (empty = valid).

    When partial=True (for PUT), fields are optional but checked if present.
    """
    errors = []
    if not isinstance(data, dict):
        return ['Request body must be a JSON object']

    if not partial:
        if not data.get('employee_id'):
            errors.append('employee_id is required')
        if not data.get('name'):
            errors.append('name is required')

    emp_id = data.get('employee_id')
    if emp_id is not None:
        if not isinstance(emp_id, str) or not emp_id.strip():
            errors.append('employee_id must be a non-empty string')
        elif len(emp_id) > 20:
            errors.append('employee_id must be 20 characters or fewer')

    name = data.get('name')
    if name is not None:
        if not isinstance(name, str) or not name.strip():
            errors.append('name must be a non-empty string')
        elif len(name) > 100:
            errors.append('name must be 100 characters or fewer')

    basic = data.get('basic_salary')
    if basic is not None:
        try:
            basic_d = Decimal(str(basic))
            if not basic_d.is_finite():
                errors.append('basic_salary must be a valid number')
            elif basic_d < 0:
                errors.append('basic_salary must be zero or positive')
        except (InvalidOperation, ValueError):
            errors.append('basic_salary must be a valid number')

    allow = data.get('allowances')
    if allow is not None:
        try:
            allow_d = Decimal(str(allow))
            if not allow_d.is_finite():
                errors.append('allowances must be a valid number')
            elif allow_d < 0:
                errors.append('allowances must be zero or positive')
        except (InvalidOperation, ValueError):
            errors.append('allowances must be a valid number')

    tin = data.get('tin')
    if tin is not None and tin != '':
        tin_s = str(tin)
        if not tin_s.isdigit():
            errors.append('TIN must contain only digits')
        elif len(tin_s) not in (9, 10):
            errors.append('TIN must be 9 or 10 digits')

    fin = data.get('fayda_fin')
    if fin is not None and fin != '':
        fin_s = str(fin).strip()
        if not fin_s.isdigit():
            errors.append('Fayda FIN must contain only digits')
        elif len(fin_s) != 12:
            errors.append('Fayda FIN must be exactly 12 digits')

    return errors


def company_required(f):
    """Ensure user belongs to a company that exists in the database."""

    @wraps(f)
    def decorated(*args, **kwargs):
        user = _get_current_user()
        cid = _get_company_id()
        if user is None or not cid:
            return jsonify({'error': 'Unauthorized'}), 401
        if not _company_exists(cid):
            return jsonify(
                {'error': 'Company not found', 'detail': 'The company associated with your account no longer exists.'}
            ), 404
        return f(*args, **kwargs)

    return decorated


def api_role_required(*roles, audit_denial=False):
    """Restrict API access to specific roles. Supports API tokens."""

    def decorator(f):
        @wraps(f)
        def decorated(*args, **kwargs):
            user = _get_current_user()
            company_id = _get_company_id()
            effective_role = user.get_role_for_company(company_id)
            if effective_role not in roles:
                if audit_denial and effective_role is not None:
                    from payroll_engine.shared import create_audit_log

                    create_audit_log(
                        company_id=company_id,
                        user_id=user.id,
                        action='permission_denied',
                        details={'route': request.endpoint, 'required_roles': list(roles), 'user_role': effective_role},
                    )
                    db.session.commit()
                return jsonify({'error': 'Forbidden', 'required_roles': list(roles), 'your_role': effective_role}), 403
            return f(*args, **kwargs)

        return decorated

    return decorator


# --- Employee endpoints ---


@api.route('/employees', methods=['GET'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
def list_employees():
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 50, type=int)
    per_page = min(per_page, 200)  # hard cap

    query = Employee.query.filter_by(company_id=_get_company_id(), is_deleted=False).order_by(Employee.name)

    pagination = query.paginate(page=page, per_page=per_page, error_out=False)
    employees = pagination.items

    return jsonify(
        {
            'employees': [
                {
                    'id': e.id,
                    'employee_id': e.employee_id,
                    'name': e.name,
                    'basic_salary': e.basic_salary,
                    'allowances': e.allowances,
                    'bank_or_telebirr': e.bank_or_telebirr,
                }
                for e in employees
            ],
            'pagination': {
                'page': pagination.page,
                'per_page': pagination.per_page,
                'total': pagination.total,
                'pages': pagination.pages,
                'has_next': pagination.has_next,
                'has_prev': pagination.has_prev,
            },
        }
    )


@api.route('/employees', methods=['POST'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
@limiter.limit('30 per minute')
def create_employee():
    from .services.employee_service import save_new_employee

    data = request.get_json()
    company_id = _get_company_id()
    if isinstance(data, dict):
        raw_id = data.get('employee_id')
        if isinstance(raw_id, str):
            # Normalize whitespace up front so stored IDs match the bulk
            # import's stripped form and cannot create whitespace near-dupes.
            data['employee_id'] = raw_id.strip()
        raw_id = data.get('employee_id')
        if raw_id is None or (isinstance(raw_id, str) and not raw_id):
            # Auto-generate the next free ID — mirrors the Quick Start wizard
            # and the bulk import, so companies without their own ID scheme
            # still work. uq_employee_company_empid spans soft-deleted rows,
            # so the generated ID must skip those too.
            used_ids = {
                row[0]
                for row in Employee.with_deleted()
                .filter_by(company_id=company_id)
                .with_entities(Employee.employee_id)
                .all()
            }
            next_num = 1
            while f'EMP{next_num:03d}' in used_ids:
                next_num += 1
            data['employee_id'] = f'EMP{next_num:03d}'
    errors = _validate_employee_data(data)
    if errors:
        return jsonify({'error': 'Validation failed', 'details': errors}), 422
    existing = Employee.with_deleted().filter_by(company_id=company_id, employee_id=data['employee_id'])
    if existing.first():
        return jsonify({'error': 'Employee ID already exists (including deleted employees)'}), 409

    # Billing tier cap: the single-create API must enforce the same plan limit
    # as the form add and bulk import.
    from payroll_engine.billing import check_employee_slot

    company = db.session.get(Company, company_id)
    if company is not None:
        slot_ok, slot_error = check_employee_slot(company)
        if not slot_ok:
            return jsonify({'error': slot_error}), 402

    emp = Employee(
        employee_id=data['employee_id'],
        name=data['name'],
        basic_salary=data.get('basic_salary', 0),
        allowances=data.get('allowances', 0),
        bank_or_telebirr=data.get('bank_or_telebirr', ''),
        tin=data.get('tin'),
        fayda_fin=data.get('fayda_fin'),
        company_id=company_id,
    )
    actor = _get_current_user()
    try:
        save_new_employee(emp, actor, data.get('salary_reason'))
    except SalaryChangeRefusedError as refusal:
        record_salary_refusal(company_id, actor.id, refusal)
        return jsonify({'error': str(refusal)}), refusal.status
    except IntegrityError:
        if existing.first():
            return jsonify({'error': 'Employee ID already exists (concurrent create)'}), 409
        raise

    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(company_id)
    return jsonify({'id': emp.id, 'employee_id': emp.employee_id}), 201


@api.route('/employees/<int:emp_id>', methods=['GET'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
def get_employee(emp_id):
    emp = Employee.query.filter_by(id=emp_id, company_id=_get_company_id(), is_deleted=False).first_or_404()
    return jsonify(
        {
            'id': emp.id,
            'employee_id': emp.employee_id,
            'name': emp.name,
            'basic_salary': emp.basic_salary,
            'allowances': emp.allowances,
            'fayda_fin': emp.fayda_fin,
            'bank_or_telebirr': emp.bank_or_telebirr,
            'tin': emp.tin,
        }
    )


@api.route('/employees/<int:emp_id>', methods=['PUT'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant', audit_denial=True)
@limiter.limit('30 per minute')
def update_employee(emp_id):
    from payroll_engine.shared import create_audit_log

    company_id, actor = _get_company_id(), _get_current_user()
    emp = Employee.query.filter_by(id=emp_id, company_id=company_id, is_deleted=False).with_for_update().first_or_404()
    data = request.get_json()
    errors = _validate_employee_data(data, partial=True)
    if errors:
        return jsonify({'error': 'Validation failed', 'details': errors}), 422
    try:
        basic = salary_amount(data.get('basic_salary', emp.basic_salary))
        allowances = salary_amount(data.get('allowances', emp.allowances))
    except (InvalidOperation, ValueError):
        return jsonify({'error': 'Salary and allowances must be valid non-negative amounts.'}), 422

    old_values, new_values = salary_values(emp, basic, allowances)
    reason = None
    if old_values:
        try:
            reason = authorize_salary_change(company_id, actor, emp, data)
        except SalaryChangeRefusedError as refusal:
            record_salary_refusal(company_id, actor.id, refusal)
            return jsonify({'error': str(refusal)}), refusal.status

    if 'bank_or_telebirr' in data and data['bank_or_telebirr'] != emp.bank_or_telebirr:
        old_values['bank_or_telebirr'] = emp.bank_or_telebirr
        new_values['bank_or_telebirr'] = str(data['bank_or_telebirr'])
    if data.get('fayda_fin'):
        from payroll_engine.models import validate_fayda_fin

        is_valid, normalized, error = validate_fayda_fin(str(data['fayda_fin']))
        if not is_valid:
            return jsonify({'error': f'Fayda FIN: {error}'}), 422
        data['fayda_fin'] = normalized

    try:
        for field in ('name', 'bank_or_telebirr', 'tin'):
            if field in data:
                setattr(emp, field, data[field])
        if 'fayda_fin' in data:
            emp.fayda_fin = data['fayda_fin'] or None
        if 'basic_salary' in old_values:
            emp.basic_salary = basic
        if 'allowances' in old_values:
            emp.allowances = allowances
        if reason:
            stage_salary_change(
                company_id, actor, emp, reason, old_values, new_values, action='employee_salary_changed'
            )
        elif old_values:
            create_audit_log(
                company_id=company_id,
                user_id=actor.id,
                action='employee_salary_changed',
                details={
                    'employee_id': emp.employee_id,
                    'employee_name': emp.name,
                    'old_values': old_values,
                    'new_values': new_values,
                },
            )
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    from payroll_engine import trust_cache

    trust_cache.invalidate_trust_cache(_get_company_id())
    return jsonify({'id': emp.id, 'employee_id': emp.employee_id})


@api.route('/employees/<int:emp_id>', methods=['DELETE'])
@api_token_or_login_required
@company_required
@api_role_required('owner')
@limiter.limit('10 per minute')
def delete_employee(emp_id):
    emp = Employee.query.filter_by(id=emp_id, company_id=_get_company_id(), is_deleted=False).first_or_404()
    # Capture identity BEFORE deletion — the audit row and the delete must
    # commit atomically so a destructive action can never go unlogged.
    emp_ref = {'employee_id': emp.employee_id, 'employee_name': emp.name}
    try:
        log = AuditLog(
            company_id=_get_company_id(),
            user_id=_get_current_user().id,
            action='employee_deleted_api',
            details=emp_ref,
        )
        db.session.add(log)
        db.session.delete(emp)
        db.session.commit()
        from payroll_engine import trust_cache

        trust_cache.invalidate_trust_cache(_get_company_id())
    except IntegrityError:
        db.session.rollback()
        return jsonify(
            {
                'error': 'Cannot delete employee with payroll history. Use deactivation instead.',
                'suggestion': f'POST /api/v1/employees/{emp_id}/deactivate',
            }
        ), 409
    return jsonify({'message': 'Deleted'})


# --- Payroll Run endpoints ---


@api.route('/payroll-runs', methods=['GET'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
def list_payroll_runs():
    runs = PayrollRun.query.filter_by(company_id=_get_company_id()).order_by(PayrollRun.run_date.desc()).all()
    return jsonify(
        [
            {
                'id': r.id,
                'run_date': r.run_date.isoformat(),
                'status': r.status,
                'payslip_count': len(r.payslips),
            }
            for r in runs
        ]
    )


@api.route('/payroll-runs/<int:run_id>', methods=['GET'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
def get_payroll_run(run_id):
    run = PayrollRun.query.filter_by(id=run_id, company_id=_get_company_id()).first_or_404()
    return jsonify(
        {
            'id': run.id,
            'run_date': run.run_date.isoformat(),
            'status': run.status,
            'payslips': [
                {
                    'id': p.id,
                    'employee_id': p.employee_id,
                    'gross_salary': p.gross_salary,
                    'tax': p.tax,
                    'net_pay': p.net_pay,
                    'pdf_status': p.pdf_status,
                }
                for p in run.payslips
            ],
        }
    )


# --- Payslip endpoints ---


@api.route('/payslips/<int:payslip_id>/download', methods=['GET'])
@api_token_or_login_required
@company_required
def download_payslip(payslip_id):
    import os

    from flask import send_file

    # Tenant-scoped fetch: 404 (not 403) so payslip IDs are not enumerable
    payslip = Payslip.query.filter_by(id=payslip_id, company_id=_get_company_id()).first_or_404()
    # Owners/accountants see all payslips; everyone else only their own
    user = _get_current_user()
    effective_role = user.get_role_for_company(_get_company_id()) if user is not None else None
    if effective_role not in ('owner', 'accountant'):
        employee = Employee.query.filter_by(id=payslip.employee_id, company_id=_get_company_id()).first()
        if employee is None or employee.user_id != user.id:
            return jsonify({'error': 'Not found'}), 404
    PayrollRun.query.filter_by(id=payslip.payroll_run_id, company_id=_get_company_id()).first()
    if not payslip.pdf_file_path or not os.path.exists(payslip.pdf_file_path):
        return jsonify({'error': 'PDF not found'}), 404
    return send_file(payslip.pdf_file_path, as_attachment=True)


# --- Audit Log endpoints ---


@api.route('/audit-logs', methods=['GET'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
def list_audit_logs():
    logs = AuditLog.query.filter_by(company_id=_get_company_id()).order_by(AuditLog.timestamp.desc()).limit(100).all()
    return jsonify(
        [
            {
                'id': l.id,
                'action': l.action,
                'timestamp': l.timestamp.isoformat(),
                'details': l.details,
            }
            for l in logs
        ]
    )


# --- Impact Preview API ---


def _convert(obj):
    """Convert Decimal to string for JSON serialization."""
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, dict):
        return {k: _convert(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_convert(v) for v in obj]
    return obj


@api.route('/impact/salary-raise', methods=['POST'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
def impact_salary_raise():
    """Preview impact of a salary raise."""
    from payroll_engine.impact import preview_salary_raise

    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body required'}), 400
    try:
        result = preview_salary_raise(
            current_basic=data.get('current_basic', 0),
            current_allowances=data.get('current_allowances', 0),
            new_basic=data.get('new_basic', 0),
            new_allowances=data.get('new_allowances', 0),
            employee_name=data.get('employee_name', 'Employee'),
        )
        return jsonify(_convert(result))
    except Exception:
        current_app.logger.exception('Impact salary-raise preview failed')
        return jsonify({'error': 'Unable to calculate impact. Please check your inputs and try again.'}), 400


@api.route('/impact/new-hire', methods=['POST'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
def impact_new_hire():
    """Preview cost of hiring a new employee."""
    from payroll_engine.impact import preview_new_hire

    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body required'}), 400
    try:
        result = preview_new_hire(
            basic_salary=data.get('basic_salary', 0),
            allowances=data.get('allowances', 0),
            transport_allowance=data.get('transport_allowance', 0),
            employee_name=data.get('employee_name', 'New Employee'),
        )
        return jsonify(_convert(result))
    except Exception:
        current_app.logger.exception('Impact new-hire preview failed')
        return jsonify({'error': 'Unable to calculate impact. Please check your inputs and try again.'}), 400


@api.route('/impact/termination', methods=['POST'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
def impact_termination():
    """Preview cost of terminating an employee."""
    from datetime import datetime as dt

    from payroll_engine.impact import preview_termination

    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body required'}), 400
    try:
        end_date = dt.strptime(data.get('end_date', ''), '%Y-%m-%d').date()
        start_date = dt.strptime(data.get('start_date', ''), '%Y-%m-%d').date()
        result = preview_termination(
            basic_salary=data.get('basic_salary', 0),
            allowances=data.get('allowances', 0),
            start_date=start_date,
            end_date=end_date,
            termination_reason=data.get('reason', 'redundancy'),
            employee_name=data.get('employee_name', 'Employee'),
        )
        return jsonify(_convert(result))
    except Exception:
        current_app.logger.exception('Impact termination preview failed')
        return jsonify({'error': 'Unable to calculate impact. Please check your inputs and try again.'}), 400


@api.route('/impact/allowance-change', methods=['POST'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
def impact_allowance_change():
    """Preview impact of changing an allowance."""
    from payroll_engine.impact import preview_allowance_change

    data = request.get_json()
    if not data:
        return jsonify({'error': 'Request body required'}), 400
    try:
        result = preview_allowance_change(
            current_amount=data.get('current_amount', 0),
            new_amount=data.get('new_amount', 0),
            basic_salary=data.get('basic_salary', 0),
            allowance_type=data.get('allowance_type', 'transport'),
        )
        return jsonify(_convert(result))
    except Exception:
        current_app.logger.exception('Impact allowance-change preview failed')
        return jsonify({'error': 'Unable to calculate impact. Please check your inputs and try again.'}), 400


# --- API Key management ---


@api.route('/api-keys', methods=['GET'])
@api_token_or_login_required
@company_required
@limiter.limit('20 per minute')
def list_api_keys():
    """List API keys for the current company."""
    user = _get_current_user()
    cid = _get_company_id()
    keys = ApiKey.query.filter_by(user_id=user.id, company_id=cid).all()
    return jsonify(
        [
            {
                'id': k.id,
                'name': k.name,
                'is_active': k.is_active,
                'created_at': k.created_at.isoformat(),
                'last_used_at': k.last_used_at.isoformat() if k.last_used_at else None,
            }
            for k in keys
        ]
    )


@api.route('/api-keys', methods=['POST'])
@api_token_or_login_required
@company_required
@api_role_required('owner')
@limiter.limit('5 per minute')
def create_api_key():
    """Create a new API key. Returns the raw token ONCE."""
    user = _get_current_user()
    cid = _get_company_id()
    data = request.get_json() or {}
    name = data.get('name', '').strip()[:100] or None
    key, raw_token = ApiKey.create_for_user(user, cid, name=name)
    return jsonify(
        {
            'id': key.id,
            'name': key.name,
            'token': raw_token,
            'message': 'Store this token securely. It will NOT be shown again.',
        }
    ), 201


@api.route('/api-keys/<int:key_id>', methods=['DELETE'])
@api_token_or_login_required
@company_required
@api_role_required('owner')
def revoke_api_key(key_id):
    """Revoke (deactivate) an API key."""
    user = _get_current_user()
    cid = _get_company_id()
    key = ApiKey.query.filter_by(id=key_id, user_id=user.id, company_id=cid).first_or_404()
    key.revoke()
    return jsonify({'message': 'API key revoked'})


# --- Bulk Import API ---


@api.route('/employees/bulk', methods=['POST'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant', audit_denial=True)
@limiter.limit('5 per minute')
def bulk_import_employees():
    """Bulk import employees from JSON array.

    POST /api/v1/employees/bulk
    Body: {"employees": [{"name": "...", "phone": "...", "basic_salary": 10000}, ...]}

    Returns: {"imported": N, "errors": [...], "total_errors": M}
    """
    from decimal import Decimal, InvalidOperation

    from sqlalchemy.exc import IntegrityError

    from payroll_engine.models import validate_ethiopian_phone

    data = request.get_json()
    if not isinstance(data, dict) or not isinstance(data.get('employees'), list) or not data.get('employees'):
        return jsonify({'error': 'No employee data provided'}), 400

    employees = data['employees']
    if len(employees) > 500:
        return jsonify({'error': 'Maximum 500 employees per import'}), 400

    cid = _get_company_id()
    actor = _get_current_user()
    salary_reason = None

    # Billing tier cap: reject imports exceeding remaining plan headroom.
    from payroll_engine.billing import employee_count, get_plan

    company = db.session.get(Company, cid)
    if company is not None:
        headroom = max(0, get_plan(company)['max_employees'] - employee_count(cid))
        if len(employees) > headroom:
            return (
                jsonify(
                    {
                        'error': (
                            f'Your {get_plan(company)["name"]} plan allows {headroom} more '
                            f'employee(s); import contains {len(employees)}. Upgrade on the '
                            'Billing page.'
                        )
                    }
                ),
                402,
            )

    imported = 0
    errors = []

    # Every ID ever used for this company, including soft-deleted rows —
    # uq_employee_company_empid spans them, so supplied and generated IDs
    # must both avoid the full set (mirrors the Quick Start wizard).
    used_ids = {
        row[0] for row in Employee.with_deleted().filter_by(company_id=cid).with_entities(Employee.employee_id).all()
    }
    next_num = 1

    for i, emp_data in enumerate(employees):
        if not isinstance(emp_data, dict):
            errors.append({'row': i + 1, 'error': 'each employee must be a JSON object'})
            continue
        name = (emp_data.get('name') or '').strip()
        phone_raw = (emp_data.get('phone') or '').strip()
        salary_raw = emp_data.get('basic_salary', emp_data.get('salary', 0))

        # Validate phone if provided
        phone = None
        if phone_raw:
            is_valid, normalized_phone, phone_error = validate_ethiopian_phone(phone_raw)
            if not is_valid:
                errors.append({'row': i + 1, 'error': phone_error})
                continue
            phone = normalized_phone

        if not name:
            errors.append({'row': i + 1, 'error': 'missing name'})
            continue

        try:
            salary = Decimal(str(salary_raw))
            if not salary.is_finite():
                errors.append({'row': i + 1, 'error': f'invalid salary: {salary_raw}'})
                continue
            if salary < 0:
                errors.append({'row': i + 1, 'error': 'negative salary'})
                continue
        except (InvalidOperation, ValueError):
            errors.append({'row': i + 1, 'error': f'invalid salary: {salary_raw}'})
            continue

        raw_id = emp_data.get('employee_id')
        if raw_id is None or (isinstance(raw_id, str) and not raw_id.strip()):
            while f'EMP{next_num:03d}' in used_ids:
                next_num += 1
            emp_id_str = f'EMP{next_num:03d}'
        elif not isinstance(raw_id, str):
            errors.append({'row': i + 1, 'error': f'invalid employee_id {raw_id!r}: must be text like "EMP001"'})
            continue
        else:
            emp_id_str = raw_id.strip()
            if len(emp_id_str) > 20:
                errors.append({'row': i + 1, 'error': 'employee_id longer than 20 characters'})
                continue
            if emp_id_str in used_ids:
                errors.append(
                    {
                        'row': i + 1,
                        'error': (
                            f'duplicate employee_id "{emp_id_str}" '
                            '(already used in this company, including deleted employees)'
                        ),
                    }
                )
                continue
        pay_items = emp_data.get('pay_items') or []
        if not isinstance(pay_items, list) or not all(isinstance(p, dict) for p in pay_items):
            errors.append({'row': i + 1, 'error': 'pay_items must be a list of objects'})
            continue

        try:
            salary = salary_amount(salary)
            allowances = salary_amount(emp_data.get('allowances', 0))
        except (InvalidOperation, ValueError):
            errors.append({'row': i + 1, 'error': 'invalid salary or allowances'})
            continue
        old_values, new_values = salary_values(None, salary, allowances)
        if old_values and salary_reason is None:
            try:
                salary_reason = authorize_salary_change(cid, actor, None, data)
            except SalaryChangeRefusedError as refusal:
                record_salary_refusal(cid, actor.id, refusal)
                return jsonify({'error': str(refusal)}), refusal.status

        emp = Employee(
            employee_id=emp_id_str,
            name=name,
            phone=phone,
            basic_salary=salary,
            allowances=allowances,
            bank_or_telebirr=emp_data.get('bank_or_telebirr', ''),
            tin=emp_data.get('tin'),
            fayda_fin=emp_data.get('fayda_fin'),
            company_id=cid,
            employee_type=emp_data.get('employee_type', 'monthly'),
        )
        if pay_items:
            # Catalog PR 5: per-item allowances / deductions become catalog
            # assignments through the same rules as the employee page. The
            # employee and its assignments are saved together or not at all.
            problem = _bulk_pay_items(cid, emp, pay_items)
            if problem:
                errors.append({'row': i + 1, 'error': problem})
                continue
        else:
            db.session.add(emp)
        if old_values:
            stage_salary_change(
                cid, actor, emp, salary_reason, old_values, new_values, action='employee_salary_changed'
            )
        used_ids.add(emp_id_str)
        imported += 1

    try:
        db.session.commit()
    except IntegrityError:
        # Defensive: concurrent imports can pass the pre-checks and race on
        # the unique constraint. Roll the whole batch back cleanly.
        db.session.rollback()
        return (
            jsonify({'error': ('import failed and was rolled back; an employee ID collided with a concurrent import')}),
            500,
        )

    return jsonify(
        {
            'imported': imported,
            'errors': errors[:20],
            'total_errors': len(errors),
        }
    )


def _bulk_pay_items(company_id, emp, pay_items):
    """Save ``emp`` with its catalog assignments in a SAVEPOINT; return an error message or None."""
    from payroll_engine.services import employee_assignments as ea

    user = _get_current_user()
    earning_keys = {i.key for i in ea.assignable_items(company_id) if i.classification == 'earning'}
    if Decimal(str(emp.allowances or 0)) > 0 and any(
        (p.get('item_key') or '').strip() in earning_keys for p in pay_items
    ):
        return (
            'give either "allowances" or earning pay_items, not both: once an employee has a catalog '
            'earning, monthly payroll pays only catalog items'
        )
    savepoint = db.session.begin_nested()
    try:
        db.session.add(emp)
        db.session.flush()
        for n, p in enumerate(pay_items, start=1):
            try:
                item = ea.assignable_item(company_id, key=(p.get('item_key') or '').strip())
                ea.create_assignment(
                    company_id,
                    getattr(user, 'id', None),
                    emp,
                    item,
                    mode=p.get('amount_type'),
                    value=p.get('amount'),
                    start=p.get('start_date'),
                    end=p.get('end_date'),
                    label=p.get('label'),
                    source='api_bulk_import',
                )
            except ea.AssignmentError as exc:
                raise ea.AssignmentError(f'pay_items[{n}]: {exc}') from None
        savepoint.commit()
    except ea.AssignmentError as exc:
        savepoint.rollback()
        return str(exc)
    return None


# --- Accounting Export API ---


@api.route('/payroll-runs/<int:run_id>/accounting', methods=['GET'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
def get_accounting_export(run_id):
    """Get journal entries for a payroll run.

    GET /api/v1/payroll-runs/<id>/accounting?format=json

    format: json (default), csv, iif, xero, peachtree
    """

    from payroll_engine.accounting_bp import _generate_journal_entries

    cid = _get_company_id()
    journal = _generate_journal_entries(run_id, cid)

    if not journal:
        return jsonify({'error': 'No payslips found for this run'}), 404

    fmt = request.args.get('format', 'json')

    if fmt == 'json':
        # Serialize Decimal values
        def serialize(obj):
            if hasattr(obj, '__float__'):
                return float(obj)
            return obj

        result = {
            'reference': journal['reference'],
            'period': journal['period'],
            'date': journal['date'],
            'company': journal['company'],
            'balanced': journal['balanced'],
            'totals': {k: float(v) for k, v in journal['totals'].items()},
            'journal_lines': [
                {**l, 'debit': float(l['debit']), 'credit': float(l['credit'])} for l in journal['journal_lines']
            ],
            'entries': [
                {
                    **e,
                    'gross': float(e['gross']),
                    'tax': float(e['tax']),
                    'pension_employee': float(e['pension_employee']),
                    'pension_employer': float(e['pension_employer']),
                    'net_pay': float(e['net_pay']),
                }
                for e in journal['entries']
            ],
        }
        return jsonify(result)

    # CSV/IIF/Xero/Peachtree — return as file download
    from payroll_engine.accounting_bp import (
        _export_generic_csv,
        _export_peachtree,
        _export_quickbooks_iif,
        _export_xero,
    )

    exporters = {
        'csv': _export_generic_csv,
        'iif': _export_quickbooks_iif,
        'xero': _export_xero,
        'peachtree': _export_peachtree,
    }
    if fmt not in exporters:
        return jsonify({'error': f'Unknown format: {fmt}. Use: json, csv, iif, xero, peachtree'}), 400

    resp = exporters[fmt](journal)
    return resp


# --- Payroll Review Workspace API ---


@api.route('/payroll-runs/<int:run_id>/review', methods=['GET'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
@limiter.limit('30 per minute')
def get_payroll_review(run_id):
    """Payroll Review Workspace — all trust data in one API call.

    Returns: narrative, evidence, exceptions, change summary, can_approve.
    Each component is wrapped in try/except so partial data is returned on failure.
    """
    import logging

    logger = logging.getLogger('payroll_engine')

    from payroll_engine import models as trust_models
    from payroll_engine import trust_cache

    cid = _get_company_id()
    run = PayrollRun.query.filter_by(id=run_id, company_id=cid).first_or_404()

    errors = {}

    # Change Summary
    change = trust_cache.get_change_summary(run_id, cid)
    if change is None:
        try:
            change = compute_change_summary(run_id, cid, db, trust_models)
            if change:
                trust_cache.put_change_summary(run_id, cid, change)
        except Exception as e:
            logger.exception('Error computing change summary for run %d', run_id)
            errors['change_summary'] = str(e)

    # Narrative
    narrative = trust_cache.get_narrative(run_id, cid)
    if narrative is None:
        try:
            narrative = generate_narrative(change) if change else 'No data available.'
            trust_cache.put_narrative(run_id, cid, narrative)
        except Exception as e:
            logger.exception('Error generating narrative for run %d', run_id)
            narrative = 'Unable to load narrative.'
            errors['narrative'] = str(e)

    # Evidence
    evidence = trust_cache.get_evidence(run_id, cid)
    if evidence is None:
        try:
            evidence = collect_evidence(run_id, cid, db, trust_models, change)
            if evidence:
                trust_cache.put_evidence(run_id, cid, evidence)
        except Exception as e:
            logger.exception('Error collecting evidence for run %d', run_id)
            errors['evidence'] = str(e)

    # Exceptions
    exceptions = trust_cache.get_exceptions(run_id, cid)
    if exceptions is None:
        try:
            exceptions = classify_exceptions(run_id, cid, db, trust_models, change)
            if exceptions:
                trust_cache.put_exceptions(run_id, cid, exceptions)
        except Exception as e:
            logger.exception('Error classifying exceptions for run %d', run_id)
            errors['exceptions'] = str(e)

    # Build response — include whatever succeeded
    response = {
        'run_id': run.id,
        'period': run.period,
        'reference': run.reference,
        'status': run.status,
        'narrative': narrative,
        'errors': errors,
    }

    # Add can_approve only if exceptions computed successfully
    if exceptions:
        response['can_approve'] = exceptions.can_approve
    else:
        response['can_approve'] = False  # Conservative: can't approve if we can't verify

    # Add evidence only if it computed successfully
    if evidence:

        def serialize_signal(s):
            return {
                'name': s.name,
                'status': s.status,
                'category': s.category,
                'explanation': s.explanation,
                'source': s.source,
                'detail': s.detail,
                'blocking': s.blocking,
            }

        response['evidence'] = {
            'total': evidence.total,
            'passed': len(evidence.passed),
            'failed': len(evidence.failed),
            'warned': len(evidence.warned),
            'pass_rate': round(evidence.pass_rate, 1),
            'signals': [serialize_signal(s) for s in evidence.signals],
        }
    else:
        response['evidence'] = {'error': 'Unable to load evidence'}

    # Add exceptions only if they computed successfully
    if exceptions:

        def serialize_issue(i):
            return {
                'severity': i.severity,
                'code': i.code,
                'title': i.title,
                'description': i.description,
                'employee_id': i.employee_id,
                'employee_name': i.employee_name,
                'blocking': i.blocking,
                'impact': i.impact,
                'cause': i.cause,
                'recommendation': i.recommendation,
                'action_url': i.action_url,
                'estimated_time': i.estimated_time,
            }

        response['exceptions'] = {
            'total': exceptions.total,
            'critical': len(exceptions.critical),
            'high': len(exceptions.high),
            'medium': len(exceptions.medium),
            'low': len(exceptions.low),
            'summary': exceptions.summary,
            'issues': [serialize_issue(i) for i in exceptions.sorted_issues()],
        }
    else:
        response['exceptions'] = {'error': 'Unable to load exceptions'}

    return jsonify(response)


# --- Bank File API ---


@api.route('/payroll-runs/<int:run_id>/bank-file', methods=['GET'])
@api_token_or_login_required
@company_required
@api_role_required('owner', 'accountant')
def get_bank_file(run_id):
    """Generate bank bulk payment file for a payroll run.

    GET /api/v1/payroll-runs/<id>/bank-file?bank=cbe&format=csv

    bank: cbe, dashen, awash, boa, wegagen, nib, bunna, telebirr
    format: csv (default), xlsx
    """
    from payroll_engine.bank_file import bank_file_rows, generate_csv, generate_xlsx, validate_payroll_for_bank

    cid = _get_company_id()
    run = PayrollRun.query.filter_by(id=run_id, company_id=cid).first_or_404()

    if run.status not in ('completed', 'locked'):
        return jsonify({'error': 'Run must be completed before generating bank file'}), 400

    payslips = Payslip.query.filter_by(payroll_run_id=run_id, company_id=cid).all()
    if not payslips:
        return jsonify({'error': 'No payslips found'}), 404

    bank = request.args.get('bank', 'cbe')
    fmt = request.args.get('format', 'csv')

    try:
        payments = bank_file_rows(payslips, bank)
    except ValueError as exc:
        return jsonify({'error': str(exc)}), 400

    # Validate
    errors = validate_payroll_for_bank(payments, bank)
    if errors:
        return jsonify({'error': 'Validation failed', 'details': errors[:10]}), 400

    if fmt == 'xlsx':
        xlsx_data = generate_xlsx(payments, bank)
        return Response(
            xlsx_data,
            mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': f'attachment; filename=bank_{bank}_{run.reference}.xlsx'},
        )
    else:
        csv_data = generate_csv(payments, bank)
        return Response(
            csv_data,
            mimetype='text/csv',
            headers={'Content-Disposition': f'attachment; filename=bank_{bank}_{run.reference}.csv'},
        )


# --- OpenAPI / Swagger API Docs ---


@api.route('/openapi.json', methods=['GET'])
def openapi_json():
    """Return the OpenAPI specification as JSON."""
    from .openapi_spec import get_openapi_spec

    return jsonify(get_openapi_spec())


@api.route('/docs', methods=['GET'])
def api_docs():
    """Serve Swagger UI HTML page."""
    return """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>EthioPayroll API Documentation</title>
  <link rel=stylesheet href=https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css />
  <style>
    html { box-sizing: border-box; overflow: -moz-scrollbars-vertical; overflow-y: scroll; }
    *, *:before, *:after { box-sizing: inherit; }
    body { margin: 0; background: #fafafa; }
  </style>
</head>
<body>
  <div id="swagger-ui"></div>
  <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js" charset="UTF-8"></script>
  <script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-standalone-preset.js" charset="UTF-8"></script>
  <script>
    window.onload = () => {
      window.ui = SwaggerUIBundle({
        url: '/api/v1/openapi.json',
        dom_id: '#swagger-ui',
        deepLinking: true,
        presets: [
          SwaggerUIBundle.presets.apis,
          SwaggerUIStandalonePreset
        ],
        layout: "BaseLayout"
      });
    };
  </script>
</body>
</html>
"""
