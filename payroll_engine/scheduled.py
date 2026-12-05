"""
Scheduled Reports Module

Auto-generates reports on schedule:
- ERCA report on 20th of each month
- Pension report on 10th of each month
- Compliance deadline reminders

Uses APScheduler or can be triggered via cron/heartbeat.
"""

import logging
from datetime import date, datetime

from payroll_engine.compliance import (
    get_company_deadlines,
    get_deadline_for_type,
    get_upcoming_deadlines,
    period_bounds,
)
from payroll_engine.push import notify_deadline_approaching, send_push_notification

logger = logging.getLogger('payroll_engine.scheduled')


def check_deadlines_and_notify():
    """Check compliance deadlines and send notifications.

    Run this daily via heartbeat or cron.
    """
    from payroll_engine import db
    from payroll_engine.models import Company, PayrollRun, User

    date.today()
    companies = Company.query.all()

    for company in companies:
        # Get latest payroll run
        latest_run = (
            PayrollRun.query.filter_by(company_id=company.id, status='completed')
            .order_by(PayrollRun.run_date.desc())
            .first()
        )

        if not latest_run:
            continue

        # Issue #133: real period start/end from the run.
        period_start, period_end = period_bounds(latest_run.run_date)
        payroll_date = period_end.isoformat()
        deadlines = get_upcoming_deadlines(
            company=company, payroll_date=payroll_date, period_start=period_start, period_end=period_end
        )

        # Get company owners
        owners = (
            db.session.query(User)
            .join(User.companies)
            .filter(User.companies.any(company_id=company.id), User.role == 'owner')
            .all()
        )

        # Use company-configurable reminder window
        from payroll_engine.compliance import get_company_deadlines

        company_deadlines = get_company_deadlines(company)
        reminder_days = company_deadlines.get('_reminder_days_before', 3)

        # Check each deadline — skip non-override (statutory defaults are informational only).
        deadline_checks = []
        for key, value in deadlines.items():
            if not key.endswith('_days_left'):
                continue
            ftype = key.replace('_days_left', '')
            # Statutory defaults are informational only — no binding reminders.
            if not deadlines.get(f'{ftype}_override'):
                continue
            label = company_deadlines.get(ftype, {}).get('label', ftype.upper())
            deadline_checks.append((label, value))

        for deadline_name, days_left in deadline_checks:
            if 0 < days_left <= reminder_days:  # Due within reminder window
                for owner in owners:
                    notify_deadline_approaching(user_id=owner.id, deadline_name=deadline_name, days_left=days_left)
                    logger.info(f'Notified {owner.email} about {deadline_name} ({days_left}d)')


def generate_monthly_erca_reminder():
    """Generate ERCA filing reminder on 20th of each month.

    Called by cron or heartbeat on the 20th.

    Company override dates keep current behaviour: for override companies,
    push only when no payroll run exists this month (old monthly ERCA
    reminder condition). Statutory defaults are informational only.
    """
    from payroll_engine import db
    from payroll_engine.models import Company, PayrollRun, User

    today = date.today()
    if today.day != 20:
        return  # Only run on 20th

    companies = Company.query.all()

    for company in companies:
        company_deadlines = get_company_deadlines(company)
        erca_cfg = company_deadlines.get('erca', {})
        # Statutory defaults are informational only — no binding reminder for them.
        if not erca_cfg.get('override'):
            continue

        # Old monthly ERCA reminder condition: push only if no payroll run this month.
        current_month_run = PayrollRun.query.filter(
            PayrollRun.company_id == company.id,
            PayrollRun.status == 'completed',
            db.extract('year', PayrollRun.run_date) == today.year,
            db.extract('month', PayrollRun.run_date) == today.month,
        ).first()

        if current_month_run:
            continue  # Payroll run this month — no reminder needed.

        # No payroll run this month — remind owner of the ERCA deadline.
        period_start, period_end = period_bounds(today)
        erca_deadline = get_deadline_for_type(company, 'erca', period_start, period_end)

        owners = (
            db.session.query(User)
            .join(User.companies)
            .filter(User.companies.any(company_id=company.id), User.role == 'owner')
            .all()
        )

        for owner in owners:
            body = f'ERCA filing due {erca_deadline.isoformat() if erca_deadline else "soon"}. Confirm with your tax centre.'
            send_push_notification(
                user_id=owner.id,
                title='ERCA Filing Due',
                body=body,
                url='/payroll/spreadsheet',
                notif_type='deadline',
            )


def generate_payroll_summary_email(company_id, run_id):
    """Generate a plain-text payroll summary for email.

    Can be sent via email service or WhatsApp.
    """
    from payroll_engine.ethiopian_calendar import format_ethiopian_period
    from payroll_engine.models import Company, Employee, PayrollRun, Payslip

    run = PayrollRun.query.filter_by(id=run_id, company_id=company_id).first()
    company = Company.query.get(company_id)

    if not run or not company:
        return None

    payslips = Payslip.query.filter_by(payroll_run_id=run_id, company_id=run.company_id).all()

    total_gross = sum(ps.gross_salary or 0 for ps in payslips)
    total_tax = sum(ps.tax or 0 for ps in payslips)
    total_pension = sum(ps.employee_pension or 0 for ps in payslips)
    total_net = sum(ps.net_pay or 0 for ps in payslips)

    period = format_ethiopian_period(run.run_date) if run.run_date else (run.period or '')

    lines = [
        f'Payroll Summary — {company.name}',
        f'Period: {period}',
        f'Employees: {len(payslips)}',
        '',
        f'Total Gross: ETB {total_gross:,.2f}',
        f'Total Tax: ETB {total_tax:,.2f}',
        f'Total Pension: ETB {total_pension:,.2f}',
        f'Total Net Pay: ETB {total_net:,.2f}',
        '',
        'Per Employee:',
    ]

    for ps in payslips:
        emp = Employee.query.filter_by(id=ps.employee_id, company_id=company_id).first()
        if emp:
            lines.append(f'  {emp.name}: ETB {ps.net_pay:,.2f}')

    lines.append('')
    lines.append(f'Generated by EthioPayroll — {datetime.now().strftime("%Y-%m-%d %H:%M")}')

    return '\n'.join(lines)
