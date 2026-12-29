"""Notification service — in-app + WhatsApp delivery.

Usage:
    from payroll_engine.notifications import notify
    notify(company_id, user_id, "Payroll approved", employee_phone="+251911234567")

Employee salary WhatsApps have exactly one post-commit path:
`notify_payroll_approved`. They are opt-in per company and their start or
delivery failures can never affect the approval outcome. Logs contain IDs and
counts only — never phone numbers, names or provider response payloads.
"""

import logging
import os
import threading

from payroll_engine import db
from payroll_engine.models import Notification

logger = logging.getLogger('payroll_engine.notifications')

# WhatsApp Business API configuration (set env vars to enable)
WHATSAPP_API_URL = os.environ.get('WHATSAPP_API_URL', '')
WHATSAPP_API_TOKEN = os.environ.get('WHATSAPP_API_TOKEN', '')
WHATSAPP_ENABLED = bool(WHATSAPP_API_URL and WHATSAPP_API_TOKEN)


def create_in_app_notification(company_id, user_id, message, notif_type='info', link=None):
    """Create an in-app notification."""
    notif = Notification(
        company_id=company_id,
        user_id=user_id,
        message=message,
        type=notif_type,
        link=link,
    )
    db.session.add(notif)
    db.session.flush()  # flush, don't commit — caller owns the transaction
    return notif


def send_whatsapp(phone, message):
    """Send a WhatsApp message via the Business API.

    Returns True if sent, False if skipped (not configured) or failed.
    """
    if not WHATSAPP_ENABLED:
        logger.debug('WhatsApp not configured, skipping')
        return False

    if not phone:
        logger.warning('WhatsApp skipped: no recipient')
        return False

    # Normalize phone
    phone = phone.replace(' ', '').replace('+', '')
    if phone.startswith('0'):
        phone = '251' + phone[1:]

    try:
        import requests

        resp = requests.post(
            WHATSAPP_API_URL,
            headers={
                'Authorization': f'Bearer {WHATSAPP_API_TOKEN}',
                'Content-Type': 'application/json',
            },
            json={
                'messaging_product': 'whatsapp',
                'to': phone,
                'type': 'text',
                'text': {'body': message},
            },
            timeout=10,
        )
        if resp.status_code in (200, 201):
            logger.info('WhatsApp SENT')
            return True
        # Never log the provider's response body: it can contain recipient
        # identifiers or message content.
        logger.error('WhatsApp FAILED status=%s', resp.status_code)
        return False
    except Exception as exc:
        logger.error('WhatsApp EXCEPTION error_type=%s', type(exc).__name__)
        return False


def notify(company_id, user_id, message, notif_type='info', link=None, employee_phone=None, whatsapp_message=None):
    """Send notification via all channels: in-app + WhatsApp (if configured).

    Args:
        company_id: Company ID
        user_id: User ID for in-app notification
        message: In-app notification message
        notif_type: Notification type (info, success, warning)
        link: Optional link for the notification
        employee_phone: Employee phone for WhatsApp delivery
        whatsapp_message: WhatsApp message (defaults to in-app message)
    """
    # Always create in-app notification
    create_in_app_notification(company_id, user_id, message, notif_type, link)

    # Send WhatsApp if phone provided
    if employee_phone:
        wa_msg = whatsapp_message or message
        send_whatsapp(employee_phone, wa_msg)


def _employee_log_id(employee):
    return employee.get('employee_id') or employee.get('payslip_id') or 'unknown'


def _deliver_payroll_approved(company_id, employees_data, run_reference, run_id=None):
    """Deliver the one post-commit payroll approval notification path.

    In-app owner/accountant notices are always created. Employee salary
    WhatsApps are sent only when the company explicitly opted in.
    """
    from payroll_engine.models import Company, User, UserCompany

    company = db.session.get(Company, company_id)
    if company is None:
        logger.error('payroll_notification SKIPPED company_id=%s reason=company_missing', company_id)
        return

    users = (
        User.query.join(UserCompany)
        .filter(UserCompany.company_id == company_id, User.role.in_(['owner', 'accountant']))
        .all()
    )

    for user in users:
        try:
            create_in_app_notification(
                company_id=company_id,
                user_id=user.id,
                message=f'Payroll {run_reference} has been approved for {len(employees_data)} employees. Payment is still pending.',
                notif_type='success',
                link='/payroll/runs',
            )
            db.session.commit()
        except Exception as exc:
            db.session.rollback()
            logger.error(
                'payroll_notification IN_APP_FAILED company_id=%s user_id=%s error_type=%s',
                company_id,
                user.id,
                type(exc).__name__,
            )

    if not company.salary_notifications_enabled:
        logger.info(
            'salary_notification DISABLED company_id=%s employee_count=%s',
            company_id,
            len(employees_data),
        )
        return

    sent = 0
    failed = 0
    for employee in employees_data:
        employee_id = _employee_log_id(employee)
        phone = employee.get('phone')
        name = employee.get('name', 'Employee')
        net_pay = employee.get('net', 0)

        if not phone:
            failed += 1
            logger.info(
                'salary_notification FAILED company_id=%s employee_id=%s run_id=%s reason=missing_phone',
                company_id,
                employee_id,
                run_id,
            )
            continue

        wa_msg = (
            f'Hello {name},\n\n'
            f'Your payroll has been approved with net pay of ETB {net_pay:,.2f}. Payment is handled separately.\n'
            f'Payslip: {run_reference}\n\n'
            f'Log in to view your detailed payslip.'
        )
        try:
            if send_whatsapp(phone, wa_msg):
                sent += 1
                logger.info(
                    'salary_notification SENT company_id=%s employee_id=%s run_id=%s',
                    company_id,
                    employee_id,
                    run_id,
                )
            else:
                failed += 1
                logger.info(
                    'salary_notification FAILED company_id=%s employee_id=%s run_id=%s',
                    company_id,
                    employee_id,
                    run_id,
                )
        except Exception as exc:
            # Provider errors and payloads are deliberately not logged.
            failed += 1
            logger.error(
                'salary_notification EXCEPTION company_id=%s employee_id=%s run_id=%s error_type=%s',
                company_id,
                employee_id,
                run_id,
                type(exc).__name__,
            )

    logger.info(
        'salary_notification SUMMARY company_id=%s run_id=%s sent=%s failed=%s',
        company_id,
        run_id,
        sent,
        failed,
    )


def notify_payroll_approved(company_id, employees_data, run_reference, synchronous=False, run_id=None):
    """Send notifications when payroll is approved.

    This is the ONLY path that delivers employee salary WhatsApps. It runs
    after the approval transaction commits, never from inside the payroll
    service. In production it starts a daemon thread; in tests it runs inline.
    Start and delivery failures are contained and never affect approval.

    Args:
        company_id: Company ID
        employees_data: List of dicts with employee info and payslip data
        run_reference: Payroll run reference (e.g., "PR-2026-07-001")
        synchronous: If True, run in current thread (for testing).
        run_id: Optional payroll run id for log correlation.
    """
    from flask import current_app

    app = current_app._get_current_object()

    if synchronous or app.config.get('TESTING'):
        try:
            _deliver_payroll_approved(company_id, employees_data, run_reference, run_id=run_id)
        except Exception as exc:
            logger.error(
                'payroll_notification EXCEPTION company_id=%s run_id=%s error_type=%s',
                company_id,
                run_id,
                type(exc).__name__,
            )
        return

    def runner():
        with app.app_context():
            try:
                _deliver_payroll_approved(company_id, employees_data, run_reference, run_id=run_id)
            except Exception as exc:
                logger.error(
                    'payroll_notification EXCEPTION company_id=%s run_id=%s error_type=%s',
                    company_id,
                    run_id,
                    type(exc).__name__,
                )

    try:
        thread = threading.Thread(target=runner, daemon=True)
        thread.start()
        logger.info(
            'payroll_notification STARTED company_id=%s run_id=%s employee_count=%s',
            company_id,
            run_id,
            len(employees_data),
        )
    except Exception as exc:
        # A failed thread start must never turn a committed approval into an
        # error response.
        logger.error(
            'payroll_notification START_FAILED company_id=%s run_id=%s error_type=%s',
            company_id,
            run_id,
            type(exc).__name__,
        )


def notify_leave_decision(leave, decision, manager_name=None):
    """Send notification when a leave request is approved or rejected.

    Args:
        leave: Leave object
        decision: 'approved' or 'rejected'
        manager_name: Name of the manager who made the decision
    """
    from payroll_engine.models import Employee, User

    emp = Employee.query.filter_by(id=leave.employee_id, company_id=leave.company_id, is_deleted=False).first()
    if not emp:
        return

    # Find the user linked to this employee
    user = User.query.filter_by(id=emp.user_id).first()
    if not user:
        user = User.query.filter_by(phone=emp.phone).first()
    if user:
        msg = f'Your {leave.leave_type} leave request ({leave.start_date} to {leave.end_date}) has been {decision}.'
        if manager_name:
            msg += f' by {manager_name}.'

        notify(
            company_id=leave.company_id,
            user_id=user.id,
            message=msg,
            notif_type='success' if decision == 'approved' else 'warning',
        )

    # WhatsApp to employee
    if emp.phone:
        wa_msg = (
            f'Hello {emp.name},\n\n'
            f'Your {leave.leave_type} leave request '
            f'({leave.start_date} to {leave.end_date}) has been {decision}.\n\n'
            f'Log in for details.'
        )
        send_whatsapp(emp.phone, wa_msg)
