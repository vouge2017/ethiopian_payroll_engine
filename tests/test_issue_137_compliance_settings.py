"""
Issue #137: /settings/compliance wording must not look statutory.

Covers:
  - GET for a no-override company lacks "first 10 working days" / "Art. 10(6)"
    and shows the informational wording ("confirm with your tax centre");
  - the day input prefill renders empty (not "None") when there is no override;
  - a blank POST stores no override;
  - POST day 25 stores an override that get_upcoming_deadlines flags as
    override and that _resolve_deadline (score / strip / push) treats as binding.
"""

import os
import sys
from datetime import date

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'

import pytest

from payroll_engine import create_app, db
from payroll_engine.compliance import _resolve_deadline, get_upcoming_deadlines
from payroll_engine.models import Company, User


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
    c = Company(name='Compliance Settings Co')
    db.session.add(c)
    db.session.commit()
    return c


@pytest.fixture
def client(app, company):
    user = User(email='owner@settings.test', role='owner', company_id=company.id)
    user.set_password('OwnerPass1!')
    db.session.add(user)
    db.session.commit()

    c = app.test_client()
    with c.session_transaction() as sess:
        sess['_user_id'] = str(user.id)
        sess['_fresh'] = True
    return c


def _override_day(target: date) -> int:
    """The day-of-month the override deadline resolves to for ``target``."""
    if target.month == 12:
        return date(target.year + 1, 1, 25).day
    return date(target.year, target.month + 1, 25).day


# ---------------------------------------------------------------
# GET: no-override company
# ---------------------------------------------------------------


def test_get_no_override_lacks_statutory_wording(client):
    """A company with no override must not cite Art. 10(6) / first 10 working days."""
    resp = client.get('/settings/compliance')
    assert resp.status_code == 200, resp.get_data(as_text=True)[:500]
    html = resp.get_data(as_text=True)

    assert 'first 10 working days' not in html
    assert 'Art. 10(6)' not in html

    # Informational wording is present instead.
    assert 'confirm with your tax centre' in html.lower()

    # Day inputs prefill empty (no value="None") when there is no override.
    assert 'value="None"' not in html
    assert 'name="day_erca"' in html
    assert 'name="day_pension"' in html
    assert 'name="day_pssa"' in html


def test_get_no_override_informational_label(client):
    """No-override fields are labelled as optional company dates."""
    resp = client.get('/settings/compliance')
    html = resp.get_data(as_text=True)
    assert 'Optional company date' in html
    assert 'informational only' in html


# ---------------------------------------------------------------
# POST: blank stores no override
# ---------------------------------------------------------------


def test_post_blank_stores_no_override(client, app):
    """Submitting blank day fields stores no override for any filing type."""
    resp = client.post(
        '/settings/compliance',
        data={
            'enabled_erca': 'on',
            'day_erca': '',
            'enabled_pension': 'on',
            'day_pension': '',
            'enabled_pssa': 'on',
            'day_pssa': '',
            'disbursement_days': '5',
            'reminder_days_before': '3',
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)[:500]

    with app.app_context():
        stored = db.session.get(Company, 1).compliance_deadlines or {}

    for ftype in ('erca', 'pension', 'pssa'):
        cfg = stored.get(ftype, {})
        assert cfg.get('day') is None, f'{ftype} should not store an override when blank'
        assert cfg.get('override') is False or 'override' not in cfg

    # The GET prefill is empty again (no value="None").
    html = resp.get_data(as_text=True)
    assert 'value="None"' not in html


# ---------------------------------------------------------------
# POST: day 25 stores a binding override
# ---------------------------------------------------------------


def test_post_day_25_stores_binding_override(client, app):
    """POST day 25 stores an override treated as binding by score/strip/push."""
    today = date.today()
    expected_deadline = date(today.year + 1, 1, 25) if today.month == 12 else date(today.year, today.month + 1, 25)

    resp = client.post(
        '/settings/compliance',
        data={
            'enabled_erca': 'on',
            'day_erca': '25',
            'enabled_pension': 'on',
            'day_pension': '25',
            'enabled_pssa': 'on',
            'day_pssa': '25',
            'disbursement_days': '5',
            'reminder_days_before': '3',
        },
        follow_redirects=True,
    )
    assert resp.status_code == 200, resp.get_data(as_text=True)[:500]

    with app.app_context():
        stored = db.session.get(Company, 1).compliance_deadlines or {}

    for ftype in ('erca', 'pension', 'pssa'):
        cfg = stored.get(ftype, {})
        assert cfg.get('day') == 25, f'{ftype} override day should be 25'
        # ``override`` is derived by get_company_deadlines from ``day``; day == 25
        # is the stored override.

    # get_upcoming_deadlines flags the override and resolves the override date.
    upcoming = get_upcoming_deadlines(db.session.get(Company, 1), payroll_date=today.isoformat())
    assert upcoming['erca_override'] is True
    assert upcoming['pension_override'] is True
    assert upcoming['pssa_override'] is True
    assert upcoming['erca_deadline'] == expected_deadline.isoformat()

    # _resolve_deadline (used by score / strip / push) returns the binding
    # override date instead of None.
    payroll_dt = today
    assert _resolve_deadline(db.session.get(Company, 1), 'erca', payroll_dt, payroll_dt) == expected_deadline
    assert _resolve_deadline(db.session.get(Company, 1), 'pension', payroll_dt, payroll_dt) == expected_deadline


def test_no_override_not_binding(client, app):
    """Without an override, _resolve_deadline returns None (informational only)."""
    payroll_dt = date.today()
    assert _resolve_deadline(db.session.get(Company, 1), 'erca', payroll_dt, payroll_dt) is None
    assert _resolve_deadline(db.session.get(Company, 1), 'pension', payroll_dt, payroll_dt) is None


# ---------------------------------------------------------------
# GET: override company renders its day and binding label
# ---------------------------------------------------------------


def test_get_override_renders_day_and_binding_label(client, app):
    """A company with an override shows value="25" and the "set by your company" label."""
    deadlines = {
        'erca': {'day': 25, 'enabled': True, 'label': 'ERCA Tax Filing', 'label_am': ''},
        'pension': {'day': 25, 'enabled': True, 'label': 'Pension Remittance', 'label_am': ''},
        'pssa': {'day': 25, 'enabled': True, 'label': 'PSSA Contribution', 'label_am': ''},
        'disbursement_days': 5,
        'reminder_days_before': 3,
    }
    with app.app_context():
        user = User.query.filter_by(email='owner@settings.test').first()
        company = db.session.get(Company, user.company_id)
        company.compliance_deadlines = deadlines
        db.session.commit()

    resp = client.get('/settings/compliance')
    assert resp.status_code == 200, resp.get_data(as_text=True)[:500]
    html = resp.get_data(as_text=True)

    assert 'value="25"' in html
    assert 'name="day_erca"' in html
    assert 'name="day_pension"' in html
    assert 'name="day_pssa"' in html

    # Binding label present for each override field.
    assert html.count('Set by your company') == 3
    assert 'binding for reminders, overdue and compliance score' in html
