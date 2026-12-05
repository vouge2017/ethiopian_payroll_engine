"""Issue #93 step 7: one deadline command strip replaces stacked alerts."""

import os
import sys
import uuid
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'

import payroll_engine.compliance as compliance
from payroll_engine import create_app, db
from payroll_engine.models import Company, User

STRIP = '<section class="deadline-strip"'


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


@pytest.fixture
def company(app):
    c = Company(
        name='Deadline Strip Co',
        plan_code='standard',
        billing_status='active',
        paid_until=date.today() + timedelta(days=30),
    )
    db.session.add(c)
    db.session.commit()
    return c


@pytest.fixture
def client(app, company):
    user = User(
        email=f'owner-{uuid.uuid4().hex}@test.et',
        role='owner',
        company_id=company.id,
    )
    user.set_password('FakePass123!')
    db.session.add(user)
    db.session.commit()

    c = app.test_client()
    with c.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return c


def _patch_deadlines(monkeypatch, days_by_type, override=True):
    """Supply deadline data directly; the strip must pick from these groups.

    ``override=True`` simulates a company override (binding deadline, strip
    shows). ``override=False`` simulates a statutory default (informational
    only, no strip) per the Issue #133 policy.
    """
    payload = {}
    for ftype, days in days_by_type.items():
        due = date.today() + timedelta(days=days)
        payload[f'{ftype}_deadline'] = due.isoformat()
        payload[f'{ftype}_days_left'] = days
        payload[f'{ftype}_status'] = 'danger' if days < 0 else ('warning' if days <= 3 else 'success')
        payload[f'{ftype}_override'] = override

    monkeypatch.setattr(compliance, 'get_upcoming_deadlines', lambda **kwargs: dict(payload))


def _body(client, path='/billing'):
    resp = client.get(path)
    assert resp.status_code == 200, resp.get_data(as_text=True)[:500]
    return resp.get_data(as_text=True)


def test_overdue_shows_strip_without_dismiss(monkeypatch, client):
    _patch_deadlines(monkeypatch, {'erca': -22})
    body = _body(client)

    assert body.count(STRIP) == 1
    assert 'ERCA Tax Filing is 22 days overdue' in body
    assert 'OVERDUE' in body
    assert 'DUE SOON' not in body
    assert '<button type="button" class="deadline-strip__dismiss"' not in body
    assert 'aria-label="Dismiss deadline strip"' not in body
    assert 'Due ' + (date.today() - timedelta(days=22)).strftime('%d %b %Y') in body
    assert 'View deadlines' in body
    assert 'href="/"' in body
    assert 'role="status"' in body


def test_due_soon_shows_dismiss_and_chip(monkeypatch, client):
    _patch_deadlines(monkeypatch, {'disbursement': 2})
    body = _body(client)

    assert body.count(STRIP) == 1
    assert 'Salary disbursement is due in 2 days' in body
    assert 'DUE SOON' in body
    assert 'OVERDUE' not in body
    assert '<button type="button" class="deadline-strip__dismiss" data-deadline-dismiss' in body
    assert 'aria-label="Dismiss deadline strip"' in body


def test_only_one_strip_for_three_due_deadlines(monkeypatch, client):
    _patch_deadlines(monkeypatch, {'erca': 1, 'pension': 2, 'disbursement': 3})
    body = _body(client)

    assert body.count(STRIP) == 1
    assert body.count('deadline-strip__headline') == 1
    assert '2 more deadlines need attention' in body


def test_most_urgent_deadline_chosen(monkeypatch, client):
    _patch_deadlines(monkeypatch, {'erca': -22, 'pension': -5, 'disbursement': 1})
    body = _body(client)

    assert 'ERCA Tax Filing is 22 days overdue' in body
    assert 'Pension Remittance' not in body
    assert 'Salary disbursement' not in body
    assert '2 more deadlines need attention' in body


def test_more_count_omitted_when_only_one_deadline(monkeypatch, client):
    _patch_deadlines(monkeypatch, {'pssa': 3})
    body = _body(client)

    assert 'PSSA Contribution is due in 3 days' in body
    assert 'more deadline' not in body


def test_singular_more_count_uses_singular_verb(monkeypatch, client):
    _patch_deadlines(monkeypatch, {'erca': -2, 'pension': 1})
    body = _body(client)

    assert '1 more deadline needs attention' in body


def test_nothing_due_shows_no_strip(monkeypatch, client):
    _patch_deadlines(monkeypatch, {'erca': 10, 'pension': 20, 'disbursement': 30})
    body = _body(client)

    assert STRIP not in body
    assert 'deadline-strip__headline' not in body


def test_no_override_statutory_shows_no_strip(monkeypatch, client):
    """Issue #133: a statutory default (no company override) must NOT show a strip."""
    _patch_deadlines(monkeypatch, {'erca': -22, 'pension': 1}, override=False)
    body = _body(client)

    assert STRIP not in body
    assert 'deadline-strip__headline' not in body
    assert 'ERCA Tax Filing is 22 days overdue' not in body


def test_old_stacked_deadline_alert_markup_is_gone(monkeypatch, client):
    _patch_deadlines(monkeypatch, {'erca': -22})
    body = _body(client)

    assert '<strong>Deadline:</strong>' not in body
    assert 'alert-dismissible fade show py-2 mb-2 animate-fade-in' not in body
    assert 'deadline_alerts' not in body


def test_strip_renders_on_dashboard_and_non_dashboard_pages(monkeypatch, client):
    _patch_deadlines(monkeypatch, {'pension': 1})
    dashboard = _body(client, '/')
    billing = _body(client, '/billing')

    assert dashboard.count(STRIP) == 1
    assert billing.count(STRIP) == 1
    assert 'Pension Remittance is due in 1 day' in dashboard
    assert 'Pension Remittance is due in 1 day' in billing


def test_custom_deadline_uses_its_human_label(monkeypatch, client, company):
    company.compliance_deadlines = {'custom_deadlines': [{'name': 'VAT Return', 'day': 5}]}
    db.session.commit()
    _patch_deadlines(monkeypatch, {'vat_return': 2})
    body = _body(client)

    assert 'VAT Return is due in 2 days' in body
