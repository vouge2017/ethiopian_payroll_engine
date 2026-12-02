"""Wave 4 job 3: the free-plan employee cap must say so instead of failing silently.

On a Free plan with 5 active employees, submitting Add Employee for a 6th
employee must surface a clear user-facing cap notice (inline alert + upgrade
link), must not create the Employee row and must not write a creation audit.

The Free plan notice wording (English source of truth):
    "Free plan limit reached: {used} of {max} employees. Upgrade your plan to add more."
"""

import os
import re
import sys
from datetime import datetime

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'

from payroll_engine import create_app, db
from payroll_engine.models import AuditLog, Company, Employee, User

FREE_CAP_NOTICE = 'Free plan limit reached: 5 of 5 employees. Upgrade your plan to add more.'


@pytest.fixture
def app():
    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


def _company(**kw):
    defaults = {'name': 'Test Co'}
    defaults.update(kw)
    c = Company(**defaults)
    db.session.add(c)
    db.session.commit()
    return c


def _owner(company_id=None, platform=False):
    u = User(
        email=f'{"plat" if platform else "own"}{datetime.utcnow().timestamp()}@t.et',
        role='owner',
        company_id=company_id,
        is_platform_admin=platform,
    )
    u.password_hash = 'x'
    db.session.add(u)
    db.session.commit()
    return u


def _login(client, user):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
        sess['active_company_id'] = user.company_id


def _add_employees(company, count):
    for i in range(count):
        db.session.add(Employee(company_id=company.id, name=f'E{i}', employee_id=f'EMP{i:03d}', basic_salary=100))
    db.session.commit()


def _submit_sixth(client):
    return client.post(
        '/employees/add',
        data={'name': 'New Hire', 'first_name': 'New', 'basic_salary': '10000'},
        follow_redirects=False,
    )


# ---------------------------------------------------------------------------
# Billing cap helper
# ---------------------------------------------------------------------------


def test_employee_cap_status_helper_reports_used_max_plan_and_allowed(app):
    from payroll_engine.billing import employee_cap_status

    company = _company(plan_code='free')
    _add_employees(company, 5)
    status = employee_cap_status(company)
    assert status['used'] == 5
    assert status['max'] == 5
    assert status['plan_name'] == 'Free'
    assert status['allowed'] is False

    db.session.expire_all()
    fresh = db.session.get(Company, company.id)
    assert employee_cap_status(fresh)['used'] == 5


# ---------------------------------------------------------------------------
# POST /employees/add at the free-plan cap
# ---------------------------------------------------------------------------


def test_free_plan_sixth_employee_post_shows_cap_alert_and_retains_form(app):
    client = app.test_client()
    company = _company(plan_code='free')
    _add_employees(company, 5)
    owner = _owner(company.id)
    _login(client, owner)

    response = _submit_sixth(client)
    assert response.status_code == 400
    html = response.get_data(as_text=True)
    assert FREE_CAP_NOTICE in html
    assert '/billing' in html
    assert 'Upgrade plan' in html

    with app.app_context():
        assert Employee.query.filter_by(company_id=company.id, is_deleted=False).count() == 5
        assert AuditLog.query.filter_by(company_id=company.id, action='employee_added').count() == 0


def test_free_plan_sixth_employee_post_keeps_entering_values(app):
    client = app.test_client()
    company = _company(plan_code='free')
    _add_employees(company, 5)
    owner = _owner(company.id)
    _login(client, owner)

    response = client.post(
        '/employees/add',
        data={'name': 'New Hire', 'first_name': 'New', 'basic_salary': '10000'},
        follow_redirects=False,
    )
    values = re.findall(r'<input[^>]*name="first_name"[^>]*>', response.get_data(as_text=True))
    assert values, 'first_name input not rendered on the refused re-render'
    assert 'value="New"' in values[0]


# ---------------------------------------------------------------------------
# GET /employees/add: persistent inline notice at the top of the form
# ---------------------------------------------------------------------------


def test_add_employee_get_at_free_cap_shows_inline_notice_and_disables_save(app):
    client = app.test_client()
    company = _company(plan_code='free')
    _add_employees(company, 5)
    owner = _owner(company.id)
    _login(client, owner)

    response = client.get('/employees/add')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert FREE_CAP_NOTICE in html
    assert '/billing' in html
    assert 'Upgrade plan' in html
    submit = re.search(r'<button[^>]*type="submit"[^>]*>', html)
    assert submit is not None, 'submit button not found'
    assert 'disabled' in submit.group(0)


def test_add_employee_get_under_free_cap_has_no_notice(app):
    client = app.test_client()
    company = _company(plan_code='free')
    _add_employees(company, 4)
    owner = _owner(company.id)
    _login(client, owner)

    response = client.get('/employees/add')
    assert response.status_code == 200
    assert FREE_CAP_NOTICE not in response.get_data(as_text=True)


def test_add_employee_get_standard_plan_under_cap_has_no_notice(app):
    client = app.test_client()
    company = _company(plan_code='standard')
    _add_employees(company, 5)
    owner = _owner(company.id)
    _login(client, owner)

    response = client.get('/employees/add')
    assert response.status_code == 200
    assert FREE_CAP_NOTICE not in response.get_data(as_text=True)


# ---------------------------------------------------------------------------
# Bulk import / API headroom
# ---------------------------------------------------------------------------


def test_bulk_import_beyond_free_cap_refuses_with_cap_message(app):
    client = app.test_client()
    company = _company(plan_code='free')
    _add_employees(company, 5)
    owner = _owner(company.id)
    _login(client, owner)

    response = client.post(
        '/api/v1/employees/bulk',
        json={'employees': [{'name': f'Bulk {i}', 'basic_salary': 100} for i in range(6)]},
    )
    assert response.status_code == 402
    assert response.is_json
    error = response.get_json()['error']
    # Already refuses beyond free-plan headroom with an upgrade-directed message.
    assert 'Free plan' in error
    assert 'Upgrade' in error
