"""Billing spine v0 — tiers, derived billing state, employee-slot cap.

Philosophy (matches the disbursement philosophy): the engine records money
movement; humans move the money. Payment = manual bank transfer by the
tenant, confirmed by the platform operator. No payment-gateway integration
in v0.

Enforcement model (derived, stateless):
    stored status   | condition                          | effective
    ----------------+------------------------------------+-----------
    suspended       | operator override                  | suspended
    any other       | plan costs 0 ETB (Free)            | active
    trialing        | no trial_end OR now <= trial_end   | trialing
    trialing        | trial expired                      | past_due
    active          | paid_until >= today                | active
    active          | today-grace <= paid_until < today  | past_due
    active          | paid_until < today - grace         | suspended

A plan that costs nothing is never gated: trial expiry, an empty paid_until
and a stale paid_until do not make it past_due or suspended. The operator's
stored 'suspended' override is still checked first and still wins.

The request gate (see enforce_billing_gate) turns these into:
    active/trialing -> full access
    past_due        -> read-only (writes redirect; API gets HTTP 402)
    suspended       -> everything except /billing redirects to blocked page
"""

import os
from datetime import date, datetime, timedelta

from flask import flash, g, jsonify, redirect, request, url_for
from flask_login import current_user

from payroll_engine import db
from payroll_engine.models import Company
from payroll_engine.schema_health import HEALTH_ENDPOINTS

Q = None  # placeholder to keep Decimal import local where used

# ---------------------------------------------------------------------------
# Plans — pricing tiers. Each plan's employee cap lives in its entry below.
# ---------------------------------------------------------------------------

# The Free-plan employee cap. Temporary: the owner will raise or remove it.
# This is the single setting every Free-plan cap path must follow.
FREE_PLAN_MAX_EMPLOYEES = 10

PLANS = {
    'free': {'name': 'Free', 'max_employees': FREE_PLAN_MAX_EMPLOYEES, 'monthly_etb': 0},
    'standard': {'name': 'Standard', 'max_employees': 25, 'monthly_etb': 500},
    'pro': {'name': 'Pro', 'max_employees': 100, 'monthly_etb': 1500},
}
DEFAULT_PLAN = 'free'
TRIAL_DAYS = 30
BILLING_GRACE_DAYS = 7

# Where tenants send money. Operator: replace via env vars or edit here.
BANK_DETAILS = {
    'bank_name': os.environ.get('BILLING_BANK_NAME', 'Commercial Bank of Ethiopia'),
    'account_name': os.environ.get('BILLING_ACCOUNT_NAME', 'EthioPayroll PLC'),
    'account_number': os.environ.get('BILLING_ACCOUNT_NUMBER', '1000123456789'),
    'telebirr': os.environ.get('BILLING_TELEBIRR', ''),
}

WRITE_METHODS = {'POST', 'PUT', 'PATCH', 'DELETE'}

# Endpoints reachable regardless of billing state.
ALWAYS_EXEMPT = {
    'static',
    'health',
    # auth
    'auth.login',
    'auth.logout',
    'auth.register',
    'auth.forgot_password',
    'auth.reset_password',
    'auth.google_login',
    'auth.google_callback',
    'auth.google_register',
    'auth.set_language',
    # billing self-service
    'billing.view',
    'billing.submit_payment',
    'billing.blocked',
}


def get_plan(company):
    """Return the plan dict for a company (falling back safely).

    The Free plan's cap is read from FREE_PLAN_MAX_EMPLOYEES at call time, so
    changing that one setting changes every path that reads the plan.
    """
    plan = PLANS.get(getattr(company, 'plan_code', None) or DEFAULT_PLAN, PLANS[DEFAULT_PLAN])
    if plan is PLANS[DEFAULT_PLAN]:
        return {**plan, 'max_employees': FREE_PLAN_MAX_EMPLOYEES}
    return plan


def _as_date(value):
    """Coerce datetime/date to date."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return None


def effective_billing_status(company, today=None):
    """Compute the enforceable billing state (see module docstring table)."""
    stored = getattr(company, 'billing_status', None) or 'trialing'
    today = today or date.today()

    if stored == 'suspended':
        return 'suspended'

    # A plan that costs 0 ETB is never gated. This is the Free tier: it has
    # no invoice to settle, so trial expiry or a stale paid_until must not
    # turn it read-only. The operator's suspension above still wins.
    if get_plan(company)['monthly_etb'] == 0:
        return 'active'

    if stored == 'active':
        paid_until = _as_date(getattr(company, 'paid_until', None))
        if paid_until is None:
            return 'past_due'
        if paid_until >= today:
            return 'active'
        if paid_until < today - timedelta(days=BILLING_GRACE_DAYS):
            return 'suspended'
        return 'past_due'

    # trialing
    trial_end = _as_date(getattr(company, 'trial_ends_at', None))
    if trial_end is None:
        # Grandfathered companies (column added with NULL): unlimited trial
        # until the operator activates billing for them explicitly.
        return 'trialing'
    if today <= trial_end:
        return 'trialing'
    return 'past_due'


def employee_count(company_id):
    """Count active (non-deleted) employees for tier capping."""
    from payroll_engine.models import Employee

    return Employee.query.filter_by(company_id=company_id, is_deleted=False).count()


def employee_cap_status(company):
    """Return the employee cap facts for the add-employee flow (read-only helper).

    Returns a dict with the plan name, used/max employee counts and whether a
    further employee is still allowed. check_employee_slot builds its error
    message from this and keeps its behaviour unchanged.
    """
    plan = get_plan(company)
    used = employee_count(company.id)
    max_employees = plan['max_employees']
    return {
        'plan_name': plan['name'],
        'used': used,
        'max': max_employees,
        'allowed': used < max_employees,
    }


def check_employee_slot(company, requested=1):
    """Return (ok, error_message) for adding `requested` employees under the plan cap.

    The default of one keeps the existing single-employee message unchanged.
    Callers importing a batch pass the whole batch size so the cap is checked
    before anything is written and the batch is never silently truncated.
    """
    status = employee_cap_status(company)
    remaining = max(0, status['max'] - status['used'])
    if requested > remaining:
        if requested == 1:
            return False, (
                f'{status["plan_name"]} plan limit reached: {status["used"]} of {status["max"]} employees. '
                f'Upgrade your plan to add more.'
            )
        return False, (
            f'{status["plan_name"]} plan limit reached: {status["used"]} of {status["max"]} employees. '
            f'This request adds {requested} employee(s) but only {remaining} slot(s) remain. '
            f'Upgrade your plan to add more.'
        )
    return True, None


def company_for_request():
    """Resolve + cache the active Company for this request (None if unresolvable)."""
    if getattr(g, '_billing_company', None) is not None:
        return g._billing_company
    company_id = getattr(current_user, 'company_id', None)
    from flask import session

    company_id = session.get('active_company_id', company_id)
    company = db.session.get(Company, company_id) if company_id else None
    g._billing_company = company
    return company


def enforce_billing_gate():
    """Flask before_request hook: turn billing state into access control."""
    if request.endpoint in HEALTH_ENDPOINTS or request.endpoint in ALWAYS_EXEMPT or request.endpoint is None:
        return None
    if not current_user.is_authenticated:
        return None
    if getattr(current_user, 'is_platform_admin', False):
        return None  # operator account manages all tenants

    company = company_for_request()
    if company is None:
        return None  # pre-setup accounts have nothing to bill yet

    status = effective_billing_status(company)
    g.billing_status = status
    g.billing_plan = get_plan(company)

    endpoint_is_platform = (request.endpoint or '').startswith('platform.')
    billing_allowed = request.endpoint in ALWAYS_EXEMPT or endpoint_is_platform

    if status == 'suspended' and not billing_allowed:
        if request.path.startswith('/api/'):
            return jsonify({'error': 'Account suspended. Contact support.'}), 402
        return redirect(url_for('billing.blocked'))

    if status == 'past_due' and request.method in WRITE_METHODS and not billing_allowed:
        if request.path.startswith('/api/'):
            return jsonify({'error': 'Payment overdue — read-only mode.', 'billing_status': status}), 402
        flash(
            'Your payment is overdue. The account is read-only until you settle the invoice on the Billing page.',
            'warning',
        )
        return redirect(url_for('billing.view'))

    return None
