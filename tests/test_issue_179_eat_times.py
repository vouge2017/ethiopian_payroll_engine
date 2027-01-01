"""Issue #179: EAT display for settlement and audit log times.

- Storage stays UTC.
- One Jinja filter `eat_time` converts UTC to Africa/Addis_Ababa (+3, no DST)
  and labels it 'EAT', e.g. 15:38 UTC → 18:38 EAT.
- Used on settlement_detail.html and audit_log.html only.
"""

import os
import sys
from datetime import UTC, date, datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from payroll_engine import db
from payroll_engine.models import (
    AuditLog,
    Company,
    Employee,
    FinalSettlement,
    TenantQuery,
    User,
)

END_DT = datetime(2026, 7, 31, 15, 38, tzinfo=UTC)
END_DATE = date(2026, 7, 31)


@pytest.fixture
def app():
    from payroll_engine import create_app

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        from helpers import seed_synthetic_payroll_rule

        seed_synthetic_payroll_rule()
        for model in [Employee, FinalSettlement, AuditLog, User, Company]:
            TenantQuery.register_model(model)
        yield app
        db.drop_all()


def test_eat_time_filter_converts_utc_to_eat(app):
    """15:38 UTC → 18:38 EAT."""
    eat_time = app.jinja_env.filters['eat_time']
    result = eat_time(END_DT)
    assert result == '18:38 EAT'


def test_eat_time_naive_treated_as_utc(app):
    """Naive datetime is treated as UTC."""
    eat_time = app.jinja_env.filters['eat_time']
    naive = datetime(2026, 7, 31, 15, 38)  # no tzinfo
    result = eat_time(naive)
    assert result == '18:38 EAT'


def test_eat_time_none(app):
    """None input returns empty string."""
    eat_time = app.jinja_env.filters['eat_time']
    assert eat_time(None) == ''


def test_settlement_detail_shows_eat(app):
    """Rendered settlement page shows EAT label, not bare UTC."""
    company = Company(name='Synthetic Eat Co')
    company.leave_rate_confirmed_at = datetime(2026, 10, 25, 9, 0)
    db.session.add(company)
    db.session.flush()
    user = User(phone='911000911', company_id=company.id, role='owner')
    user.set_password('Test1234!')
    db.session.add(user)
    db.session.flush()
    emp = Employee(
        employee_id='SYN-EAT-1',
        name='Eat Worker',
        basic_salary=10000,
        company_id=company.id,
        start_date=date(2023, 1, 1),
    )
    db.session.add(emp)
    db.session.flush()

    from payroll_engine.services.settlement_service import create_settlement_record

    settlement = create_settlement_record(
        employee=emp,
        termination_reason='resignation',
        end_date=END_DATE,
        company_id=company.id,
        created_by=user.id,
        db_session=db.session,
        unused_leave_days=0,
    )
    db.session.commit()
    db.session.expire_all()
    settlement = db.session.get(FinalSettlement, settlement.id)
    # Override created_at to a known UTC time for the EAT display test
    settlement.created_at = END_DT
    db.session.commit()

    from flask_login import login_user

    from payroll_engine.employees_bp import settlement_detail

    with app.test_request_context(f'/settlements/{settlement.id}', method='GET'):
        login_user(user)
        resp = settlement_detail(settlement.id)
    html = resp if isinstance(resp, str) else resp.get_data(as_text=True)
    # EAT label should appear, not bare UTC time
    assert '18:38 EAT' in html
    assert '15:38' not in html


def test_audit_log_shows_eat(app):
    """Rendered audit log page shows EAT label, not bare UTC."""
    company = Company(name='Synthetic Eat Co')
    company.leave_rate_confirmed_at = datetime(2026, 10, 25, 9, 0)
    db.session.add(company)
    db.session.flush()
    user = User(phone='911000912', company_id=company.id, role='owner')
    user.set_password('Test1234!')
    db.session.add(user)
    db.session.flush()

    # Create audit log directly via model (create_audit_log doesn't accept timestamp)
    log = AuditLog(
        company_id=company.id,
        user_id=user.id,
        action='test_action',
        details={'note': 'test'},
        timestamp=END_DT,
    )
    db.session.add(log)
    db.session.commit()

    from flask_login import login_user

    from payroll_engine.reports_bp import audit_log

    with app.test_request_context('/audit-log', method='GET'):
        login_user(user)
        resp = audit_log()
    html = resp if isinstance(resp, str) else resp.get_data(as_text=True)
    assert '18:38 EAT' in html
    assert '15:38' not in html


# 22:30 UTC is 01:30 EAT on the next day: date and time must both move forward.
LATE_UTC = datetime(2026, 7, 31, 22, 30, tzinfo=UTC)


def _seed_late_company_user(phone):
    company = Company(name='Synthetic Late Co')
    company.leave_rate_confirmed_at = datetime(2026, 10, 25, 9, 0)
    db.session.add(company)
    db.session.flush()
    user = User(phone=phone, company_id=company.id, role='owner')
    user.set_password('Test1234!')
    db.session.add(user)
    db.session.commit()
    return company, user


def test_eat_datetime_filter_moves_late_utc_to_next_eat_day(app):
    eat_datetime = app.jinja_env.filters['eat_datetime']
    converted = eat_datetime(LATE_UTC)
    assert converted.date() == date(2026, 8, 1)
    assert converted.strftime('%H:%M') == '01:30'


def test_audit_log_after_22_30_utc_shows_next_day(app):
    company, user = _seed_late_company_user('911000921')
    db.session.add(
        AuditLog(
            company_id=company.id,
            user_id=user.id,
            action='test_action',
            details={'note': 'late'},
            timestamp=LATE_UTC,
        )
    )
    db.session.commit()

    from flask_login import login_user

    from payroll_engine.reports_bp import audit_log

    with app.test_request_context('/audit-log', method='GET'):
        login_user(user)
        resp = audit_log()
    html = resp if isinstance(resp, str) else resp.get_data(as_text=True)
    assert 'Aug 01, 2026' in html
    assert 'Jul 31, 2026' not in html
    assert '01:30 EAT' in html
    assert '22:30' not in html


def test_settlement_after_22_30_utc_shows_next_day(app):
    company, user = _seed_late_company_user('911000922')
    emp = Employee(
        employee_id='SYN-EAT-LATE',
        name='Late Worker',
        basic_salary=10000,
        company_id=company.id,
        start_date=date(2023, 1, 1),
    )
    db.session.add(emp)
    db.session.flush()

    from payroll_engine.services.settlement_service import create_settlement_record

    settlement = create_settlement_record(
        employee=emp,
        termination_reason='resignation',
        end_date=date(2026, 7, 15),
        company_id=company.id,
        created_by=user.id,
        db_session=db.session,
        unused_leave_days=0,
    )
    db.session.commit()
    settlement = db.session.get(FinalSettlement, settlement.id)
    settlement.created_at = LATE_UTC
    settlement.paid_at = LATE_UTC
    db.session.commit()

    from flask_login import login_user

    from payroll_engine.employees_bp import settlement_detail

    with app.test_request_context(f'/settlements/{settlement.id}', method='GET'):
        login_user(user)
        resp = settlement_detail(settlement.id)
    html = resp if isinstance(resp, str) else resp.get_data(as_text=True)
    assert 'Aug 01, 2026' in html
    assert 'Jul 31, 2026' not in html
    assert '01:30 EAT' in html
    assert '22:30' not in html


def test_payroll_results_unlock_history_after_22_30_utc_shows_next_day(app):
    from payroll_engine.models import PayrollRun

    company, user = _seed_late_company_user('911000923')
    run = PayrollRun(company_id=company.id, run_date=date(2026, 7, 10), status='locked')
    run.generate_period()
    db.session.add(run)
    db.session.commit()
    db.session.add(
        AuditLog(
            company_id=company.id,
            user_id=user.id,
            action='payroll_unlocked',
            details={'run_id': run.id, 'period': run.period, 'reference': run.reference},
            timestamp=LATE_UTC,
        )
    )
    db.session.commit()

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
    resp = client.get(f'/payroll/runs/{run.id}')
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert 'Aug 01, 2026' in html
    assert 'Jul 31, 2026' not in html
    assert '01:30 EAT' in html
    assert '22:30' not in html


def test_audit_log_csv_labels_eat_time(app):
    company, user = _seed_late_company_user('911000924')
    db.session.add(
        AuditLog(
            company_id=company.id,
            user_id=user.id,
            action='test_action',
            details={'note': 'late'},
            timestamp=LATE_UTC,
        )
    )
    db.session.commit()

    from flask_login import login_user

    from payroll_engine.reports_bp import export_audit_log

    with app.test_request_context('/reports/export/audit-log', method='GET'):
        login_user(user)
        resp = export_audit_log()
    resp.direct_passthrough = False
    body = resp.get_data(as_text=True)
    lines = body.splitlines()
    assert 'Timestamp (EAT)' in lines[0]
    assert '2026-08-01 01:30' in lines[1]
    assert 'EAT' in lines[1]
    assert '22:30' not in body
