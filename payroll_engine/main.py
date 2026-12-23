"""Main blueprint: dashboard, employees, payroll upload/results, reports."""

from datetime import date
from decimal import Decimal

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, session, url_for
from flask_login import current_user, login_required

from payroll_engine import db
from payroll_engine.compliance import compute_compliance_score, get_status_message
from payroll_engine.ethiopian_calendar import format_ethiopian_period
from payroll_engine.models import Company, Employee, OvertimeEntry, PayrollRun, Payslip, User
from payroll_engine.payroll_periods import select_completed_payroll_run

main = Blueprint('main', __name__)

# Import shared helpers (single source of truth — no duplicates)


# --- Company Setup Guard ---


@main.before_request
def require_company():
    """Route users without a default company to company selection or setup."""
    if not current_user.is_authenticated:
        return None  # Let Flask-Login handle it
    if request.endpoint in (
        'main.setup_company',
        'main.demo_mode',
        'main.companies_dashboard',
        'main.switch_company',
        'static',
        'health',
        'healthz',
        'readyz',
    ):
        return None
    if current_user.company_id is not None:
        return None
    active_company_id = session.get('active_company_id')
    if active_company_id is not None and current_user.can_access_company(active_company_id):
        return None
    if current_user.companies:
        return redirect(url_for('main.companies_dashboard'))
    return redirect(url_for('main.setup_company'))


# --- Company Setup ---


@main.route('/setup-company', methods=['GET', 'POST'])
@login_required
def setup_company():
    """Create or join a company after registration."""
    if current_user.company_id:
        return redirect(url_for('main.index'))

    if request.method == 'POST':
        action = request.form.get('action', '')

        if action == 'create':
            company_name = request.form.get('company_name', '').strip()
            if not company_name:
                flash('Company name is required.', 'danger')
                return redirect(url_for('main.setup_company'))

            existing = Company.query.filter_by(name=company_name).first()
            if existing:
                flash('A company with that name already exists. Choose a different name.', 'danger')
                return redirect(url_for('main.setup_company'))

            company = Company(name=company_name)
            db.session.add(company)
            db.session.flush()
            from payroll_engine.catalog import seed_company_catalog

            seed_company_catalog(company.id, commit=False)
            db.session.commit()

            current_user.company_id = company.id
            current_user.role = 'owner'
            current_user.must_complete_profile = False
            try:
                db.session.commit()
            except Exception as e:
                db.session.rollback()
                current_app.logger.exception('Failed to setup company: %s', e)
                # Capture in Sentry with onboarding context
                try:
                    import sentry_sdk

                    sentry_sdk.capture_exception(e)
                    sentry_sdk.set_tag('onboarding_step', 'setup_company')
                    sentry_sdk.set_tag('company_name_attempt', company_name)
                except Exception:
                    pass
                flash('Company setup failed. Please try again.', 'danger')
                return redirect(url_for('main.setup_company'))

            flash(f'Company "{company_name}" created! Welcome to EthioPayroll.', 'success')
            return redirect(url_for('main.index'))

    return render_template('setup_company.html')


# --- Multi-Company Dashboard ---


@main.route('/companies')
@login_required
def companies_dashboard():
    """
    Multi-company dashboard for accountants managing multiple clients.
    Shows all companies with payroll status, deadlines, and quick actions.
    """
    from payroll_engine.compliance import get_upcoming_deadlines

    user_companies = current_user.companies
    company_cards = []

    for company in user_companies:
        if company is None:
            continue

        selected_run_id = request.args.get('run_id', type=int)
        latest_run = select_completed_payroll_run(company.id, selected_run_id)

        # Employee count
        emp_count = Employee.query.filter_by(company_id=company.id, is_deleted=False).count()

        # Last payroll totals
        last_gross = Decimal('0')
        last_net = Decimal('0')
        last_status = 'No payroll'
        if latest_run:
            last_status = latest_run.status.replace('_', ' ').title()
            payslips = Payslip.query.filter_by(payroll_run_id=latest_run.id, company_id=company.id).all()
            last_gross = sum(p.gross_salary for p in payslips)
            last_net = sum(p.net_pay for p in payslips)

        # Upcoming deadlines — Issue #133: real period start/end from the run.
        if latest_run:
            from payroll_engine.compliance import period_bounds

            period_start, period_end = period_bounds(latest_run.run_date)
            payroll_date = period_end.isoformat()
        else:
            period_start = period_end = None
            payroll_date = date.today().isoformat()
        deadlines = get_upcoming_deadlines(
            company=company, payroll_date=payroll_date, period_start=period_start, period_end=period_end
        )

        # Role for this company
        role = current_user.get_role_for_company(company.id)

        company_cards.append(
            {
                'company': company,
                'role': role,
                'emp_count': emp_count,
                'latest_run': latest_run,
                'last_status': last_status,
                'last_gross': last_gross,
                'last_net': last_net,
                'deadlines': deadlines,
            }
        )

    return render_template(
        'companies_dashboard.html',
        company_cards=company_cards,
        year=date.today().year,
    )


@main.route('/companies/<int:company_id>/switch', methods=['GET', 'POST'])
@main.route('/switch-company/<int:company_id>', methods=['GET', 'POST'])
@login_required
def switch_company(company_id):
    """Switch active company context."""
    if not current_user.can_access_company(company_id):
        abort(403)
    session['active_company_id'] = company_id
    company = db.session.get(Company, company_id)
    flash(f'Switched to {company.name}.', 'success')
    return redirect(url_for('main.index'))


# --- Demo Mode ---


@main.route('/demo')
def demo_mode():
    """Create demo data and log in automatically."""
    if not current_app.config.get('ENABLE_DEMO_MODE', False):
        abort(404)
    from payroll_engine.demo import create_demo_data

    _company, user, _employees, _run = create_demo_data()
    # Log in as demo user
    from flask_login import login_user

    login_user(user)
    flash("Welcome to the demo! You're exploring with sample data. No real data is stored.", 'info')
    return redirect(url_for('main.index'))


# --- Dashboard ---


@main.route('/welcome')
def welcome():
    """Public product introduction; the dashboard remains authenticated."""
    if current_user.is_authenticated:
        return redirect(url_for('main.index'))
    return render_template('welcome.html')


@main.route('/')
@login_required
def index():
    """Dashboard home."""
    company = current_user.company
    if company is None:
        active_company_id = session.get('active_company_id')
        if active_company_id is not None and current_user.can_access_company(active_company_id):
            company = db.session.get(Company, active_company_id)
    if company is None:
        if current_user.companies:
            return redirect(url_for('main.companies_dashboard'))
        flash('Company not found. Please contact support.', 'danger')
        return redirect(url_for('main.setup_company'))
    if current_user.get_role_for_company(company.id) == 'employee':
        return redirect(url_for('portal.employee_dashboard'))
    employee_count = Employee.query.filter_by(company_id=company.id, is_deleted=False).count()

    # Readiness counts for Payday Readiness card
    from payroll_engine.services.readiness import get_employee_plan_status, get_readiness_counts

    readiness = get_readiness_counts(company.id)
    plan_status = get_employee_plan_status(company)

    # All completed runs for the period selector
    all_completed_runs = (
        PayrollRun.query.filter_by(company_id=company.id, status='completed')
        .order_by(PayrollRun.run_date.desc(), PayrollRun.created_at.desc(), PayrollRun.id.desc())
        .all()
    )

    # Period selection: use ?run_id=X or default to latest
    selected_run_id = request.args.get('run_id', type=int)
    selected_run = select_completed_payroll_run(company.id, selected_run_id)
    if selected_run_id and (selected_run is None or selected_run.id != selected_run_id):
        flash('Payroll run not found.', 'warning')

    recent_runs = (
        PayrollRun.query.filter_by(company_id=company.id).order_by(PayrollRun.created_at.desc()).limit(5).all()
    )

    # Use selected run for compliance scoring — Issue #133: real period start/end.
    if selected_run:
        from payroll_engine.compliance import period_bounds

        period_start, period_end = period_bounds(selected_run.run_date)
        payroll_date_str = period_end.isoformat()
    else:
        period_start = period_end = None
        payroll_date_str = date.today().isoformat()
    score, status = compute_compliance_score(
        company=company, payroll_date=payroll_date_str, period_start=period_start, period_end=period_end
    )
    status_msg = get_status_message(status)

    # Get upcoming deadlines based on selected period
    from payroll_engine.compliance import get_upcoming_deadlines

    deadlines = get_upcoming_deadlines(
        company=company, payroll_date=payroll_date_str, period_start=period_start, period_end=period_end
    )

    # Overtime summary for current month (eager-load employee to avoid N+1)
    from sqlalchemy.orm import joinedload

    from payroll_engine.overtime import DEFAULT_MAX_HOURS_MONTH as MAX_OVERTIME_HOURS_MONTH

    month_start = date.today().replace(day=1)
    ot_entries = (
        OvertimeEntry.query.options(joinedload(OvertimeEntry.employee))
        .filter_by(company_id=company.id)
        .filter(OvertimeEntry.date >= month_start)
        .all()
    )
    ot_by_employee = {}
    for entry in ot_entries:
        if entry.employee_id not in ot_by_employee:
            ot_by_employee[entry.employee_id] = {
                'name': entry.employee.name if entry.employee else '?',
                'hours': Decimal('0'),
            }
        ot_by_employee[entry.employee_id]['hours'] += entry.hours
    ot_total_hours = sum(v['hours'] for v in ot_by_employee.values())
    ot_employee_count = len(ot_by_employee)
    ot_over_limit = [
        {'name': v['name'], 'hours': round(v['hours'], 1)}
        for v in ot_by_employee.values()
        if v['hours'] > MAX_OVERTIME_HOURS_MONTH
    ]

    # Count completed payroll runs for first-run wizard
    completed_runs_count = PayrollRun.query.filter_by(company_id=company.id, status='completed').count()

    # "What happened" summary — based on selected run
    last_month_summary = None
    if selected_run:
        from payroll_engine.models import Payslip

        payslips = Payslip.query.filter_by(payroll_run_id=selected_run.id, company_id=selected_run.company_id).all()
        if payslips:
            total_net = sum(p.net_pay for p in payslips)
            total_gross = sum(p.gross_salary for p in payslips)
            total_tax = sum(p.tax for p in payslips)
            avg_salary = total_net / len(payslips) if payslips else 0
            last_month_summary = {
                'period': selected_run.reference or format_ethiopian_period(selected_run.run_date),
                'employee_count': len(payslips),
                'total_net': total_net,
                'total_gross': total_gross,
                'total_tax': total_tax,
                'avg_salary': avg_salary,
            }

    # Tax brackets for "How is tax calculated?" section
    from payroll_engine.tax import DEFAULT_BRACKETS, DEFAULT_PERSONAL_RELIEF

    tax_brackets = []
    cumulative = Decimal('0')
    for upper, rate in DEFAULT_BRACKETS:
        if upper == Decimal('Infinity'):
            tax_brackets.append({'lower': cumulative, 'upper': None, 'rate': rate * 100})
        else:
            tax_brackets.append({'lower': cumulative, 'upper': upper, 'rate': rate * 100})
            cumulative = upper

    # Trust Layer: Change Summary
    from payroll_engine.services.trust import get_payroll_change_summary

    change_summary = get_payroll_change_summary(company.id)

    return render_template(
        'dashboard.html',
        company=company,
        employee_count=employee_count,
        recent_runs=recent_runs,
        all_completed_runs=all_completed_runs,
        selected_run=selected_run,
        selected_run_id=selected_run_id,
        completed_runs_count=completed_runs_count,
        compliance_score=score,
        compliance_status=status,
        status_message=status_msg,
        deadlines=deadlines,
        year=date.today().year,
        ot_total_hours=round(ot_total_hours, 1),
        ot_employee_count=ot_employee_count,
        ot_over_limit=ot_over_limit,
        last_month_summary=last_month_summary,
        tax_brackets=tax_brackets,
        personal_relief=DEFAULT_PERSONAL_RELIEF,
        change_summary=change_summary,
        readiness=readiness,
        plan_status=plan_status,
    )


# --- Employees ---


# --- Referral Program ---


@main.route('/referral')
@login_required
def my_referral():
    """Show referral code and stats."""
    import secrets

    # Generate referral code if not exists
    if not current_user.referral_code:
        current_user.referral_code = f'EP{secrets.token_hex(4).upper()}'
        db.session.commit()

    # Count referrals
    referral_count = User.query.filter_by(referred_by=current_user.id).count()

    return render_template('referral.html', referral_code=current_user.referral_code, referral_count=referral_count)


@main.route('/referral/<code>')
def apply_referral(code):
    """Apply a referral code during registration."""
    referrer = User.query.filter_by(referral_code=code).first()
    if not referrer:
        flash('Invalid referral code.', 'danger')
        return redirect(url_for('auth.register'))

    # Store in session for use during registration
    from flask import session

    session['referral_code'] = code
    flash('You were referred! Sign up to get started.', 'info')
    return redirect(url_for('auth.register'))
