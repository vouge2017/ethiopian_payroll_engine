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
