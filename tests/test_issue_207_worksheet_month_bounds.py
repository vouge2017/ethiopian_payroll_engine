"""Regression tests for Issue #207: worksheet period_start month bounds.

Only the first day of a month is accepted, from 11 months before the current
month up to the current month (inclusive). Future months, months 12+ back, and
mid-month dates are refused on every worksheet entry point with no writes
(GET falls back to the current month).

All tests freeze ``date.today()`` so they never expire with the calendar.
"""

import os
import sys
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlparse

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'
os.environ['DB_ENCRYPTION_KEY'] = '0' * 64  # 32-byte hex

from payroll_engine import create_app, db
from payroll_engine.models import (
    AuditLog,
    Company,
    Employee,
    OvertimeEntry,
    PayrollRun,
    SpreadsheetInput,
    TaxRule,
    User,
)
from payroll_engine.models_payroll_elements import PayrollItemAssignment
from payroll_engine.services.worksheet_review import calculate_rows

FIXED_TODAY = date(2026, 12, 15)
CURRENT_MONTH = date(2026, 12, 1)
ELEVEN_BACK = date(2026, 1, 1)
TWELVE_BACK = date(2025, 12, 1)
FUTURE_MONTH = date(2027, 1, 1)
PAST_ALLOWED_MONTH = date(2026, 10, 1)
MID_MONTH_CURRENT = date(2026, 12, 15)
MID_MONTH_PAST = date(2026, 10, 15)


class FixedDate(date):
    @classmethod
    def today(cls):
        return FIXED_TODAY


class _FormInputs(HTMLParser):
    def __init__(self):
        super().__init__()
        self.values = {}

    def handle_starttag(self, tag, attrs):
        if tag != 'input':
            return
        attributes = dict(attrs)
        name = attributes.get('name')
        if name:
            self.values.setdefault(name, attributes.get('value', ''))


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setattr('payroll_engine.payroll_bp.date', FixedDate)
    monkeypatch.setattr('payroll_engine.services.worksheet.date', FixedDate)
    monkeypatch.setattr('payroll_engine.services.worksheet_review.date', FixedDate)

    app = create_app()
    app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
    )
    with app.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='synthetic-issue-207-rule',
                effective_date=date(1900, 1, 1),
                status='active',
                rules_json={
                    'brackets': [
                        {'max': 2000, 'rate': '0'},
                        {'max': 4000, 'rate': '0.15'},
                        {'max': 7000, 'rate': '0.20'},
                        {'max': 10000, 'rate': '0.25'},
                        {'max': 14000, 'rate': '0.30'},
                        {'max': None, 'rate': '0.35'},
                    ],
                    'personal_relief': 0,
                    'pension': {'employee_rate': '0.07', 'employer_rate': '0.11'},
                },
            )
        )
        company = Company(name='Issue 207 Synthetic Co')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='owner-207@example.invalid', role='owner')
        owner.set_password('Synthetic1!')
        employee = Employee(
            company_id=company.id,
            employee_id='E207',
            name='Synthetic Employee',
            basic_salary=Decimal('12000.00'),
            allowances=Decimal('0.00'),
            bank_or_telebirr='cbe:1000123456789',
            tin='1234567890',
            start_date=date(2020, 1, 1),
        )
        db.session.add_all([owner, employee])
        db.session.commit()
        ids = {'company': company.id, 'user': owner.id, 'employee': employee.id}

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(ids['user'])
        session['_fresh'] = True
        session['active_company_id'] = ids['company']

    return app, client, ids


def _form(emp_id, period_start, **changes):
    prefix = f'emp_{emp_id}_'
    data = {
        'emp_id': str(emp_id),
        'period_start': period_start if isinstance(period_start, str) else period_start.isoformat(),
        'action': 'calculate',
    }
    for key in ('ot_day', 'ot_night', 'ot_holiday', 'ot_rest', 'absences', 'advance', 'bonus'):
        data[prefix + key] = '0'
    data.update({prefix + key: str(val) for key, val in changes.items()})
    return data


def _counts(app, company_id):
    with app.app_context():
        return {
            'spreadsheet_input': SpreadsheetInput.query.filter_by(company_id=company_id).count(),
            'overtime_entry': OvertimeEntry.query.filter_by(company_id=company_id).count(),
            'advance': PayrollItemAssignment.query.filter_by(company_id=company_id).count(),
            'audit_log': AuditLog.query.filter_by(company_id=company_id).count(),
            'payroll_run': PayrollRun.query.filter_by(company_id=company_id).count(),
        }


def _period_input(html):
    parser = _FormInputs()
    parser.feed(html)
    return parser.values.get('period_start')


BAD_DATES = [
    ('2000-01-01', 'too old'),
    (FUTURE_MONTH.isoformat(), 'future'),
    (MID_MONTH_CURRENT.isoformat(), 'first day'),
    (MID_MONTH_PAST.isoformat(), 'first day'),
    (TWELVE_BACK.isoformat(), 'too old'),
    ('20261201', 'valid payroll month'),
    ('not-a-date', 'valid payroll month'),
    ('', 'valid payroll month'),
]


@pytest.mark.parametrize('bad_period,expected_fragment', BAD_DATES)
def test_save_refuses_out_of_bounds_or_mid_month_and_writes_nothing(env, bad_period, expected_fragment):
    app, client, ids = env
    before = _counts(app, ids['company'])
    response = client.post(
        '/payroll/spreadsheet',
        data=_form(ids['employee'], bad_period, ot_day='4', bonus='500', advance='300'),
    )
    assert response.status_code == 400
    assert expected_fragment in response.get_data(as_text=True).lower()
    assert _counts(app, ids['company']) == before


@pytest.mark.parametrize('bad_period,expected_fragment', BAD_DATES)
def test_autosave_refuses_out_of_bounds_or_mid_month_with_json_and_writes_nothing(env, bad_period, expected_fragment):
    app, client, ids = env
    before = _counts(app, ids['company'])
    response = client.post(
        '/payroll/spreadsheet/autosave',
        data=_form(ids['employee'], bad_period, ot_day='4', advance='300'),
    )
    assert response.status_code == 400
    payload = response.get_json()
    assert payload is not None
    assert payload['status'] == 'error'
    assert expected_fragment in payload['message'].lower()
    assert _counts(app, ids['company']) == before


@pytest.mark.parametrize('bad_period,expected_fragment', BAD_DATES)
def test_review_create_refuses_out_of_bounds_or_mid_month_and_writes_nothing(env, bad_period, expected_fragment):
    app, client, ids = env
    before = _counts(app, ids['company'])
    response = client.post('/payroll/spreadsheet/review', data={'period_start': bad_period})
    assert response.status_code == 400
    assert expected_fragment in response.get_data(as_text=True).lower()
    assert _counts(app, ids['company']) == before


@pytest.mark.parametrize('bad_period,expected_fragment', BAD_DATES)
def test_review_refresh_refuses_out_of_bounds_or_mid_month_and_writes_nothing(env, bad_period, expected_fragment):
    app, client, ids = env
    created = client.post('/payroll/spreadsheet/review', data={'period_start': CURRENT_MONTH.isoformat()})
    assert created.status_code == 302
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=ids['company']).one()
        run_id = run.id
        version_before = run.version_id
    before = _counts(app, ids['company'])

    response = client.post(
        '/payroll/spreadsheet/review',
        data={'period_start': bad_period, 'refresh_run_id': str(run_id)},
    )
    assert response.status_code == 400
    assert expected_fragment in response.get_data(as_text=True).lower()
    assert _counts(app, ids['company']) == before
    with app.app_context():
        assert db.session.get(PayrollRun, run_id).version_id == version_before


@pytest.mark.parametrize('bad_period,_expected', BAD_DATES)
def test_get_falls_back_to_current_month_for_invalid_period(env, bad_period, _expected):
    _, client, _ = env
    response = client.get('/payroll/spreadsheet', query_string={'period_start': bad_period})
    assert response.status_code == 200
    assert _period_input(response.get_data(as_text=True)) == CURRENT_MONTH.isoformat()


def test_mid_month_save_cannot_create_second_overtime_entry(env):
    app, client, ids = env
    first = client.post('/payroll/spreadsheet', data=_form(ids['employee'], CURRENT_MONTH, ot_day='4'))
    assert first.status_code == 302

    mid_save = client.post('/payroll/spreadsheet', data=_form(ids['employee'], MID_MONTH_CURRENT, ot_day='4'))
    assert mid_save.status_code == 400

    mid_autosave = client.post(
        '/payroll/spreadsheet/autosave', data=_form(ids['employee'], MID_MONTH_CURRENT, ot_day='4')
    )
    assert mid_autosave.status_code == 400
    assert mid_autosave.get_json()['status'] == 'error'

    with app.app_context():
        entries = OvertimeEntry.query.filter_by(company_id=ids['company'], employee_id=ids['employee']).all()
        assert len(entries) == 1
        assert entries[0].date == CURRENT_MONTH
        assert entries[0].hours == Decimal('4')

        rows = calculate_rows(ids['company'], CURRENT_MONTH)
        total_ot = sum(Decimal(str(e['hours'])) for e in rows[0]['worksheet_inputs']['overtime'])
        assert total_ot == Decimal('4')


def test_eleven_months_back_works_on_every_entry_point(env):
    app, client, ids = env

    page = client.get('/payroll/spreadsheet', query_string={'period_start': ELEVEN_BACK.isoformat()})
    assert page.status_code == 200
    assert _period_input(page.get_data(as_text=True)) == ELEVEN_BACK.isoformat()

    saved = client.post('/payroll/spreadsheet', data=_form(ids['employee'], ELEVEN_BACK, ot_day='2', bonus='100'))
    assert saved.status_code == 302
    assert parse_qs(urlparse(saved.headers['Location']).query).get('period_start') == [ELEVEN_BACK.isoformat()]

    autosaved = client.post('/payroll/spreadsheet/autosave', data=_form(ids['employee'], ELEVEN_BACK, ot_day='3'))
    assert autosaved.status_code == 200
    assert autosaved.get_json()['status'] == 'ok'

    reviewed = client.post('/payroll/spreadsheet/review', data={'period_start': ELEVEN_BACK.isoformat()})
    assert reviewed.status_code == 302
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=ids['company']).one()
        assert run.run_date == ELEVEN_BACK
        run_id = run.id
        entry = OvertimeEntry.query.filter_by(company_id=ids['company'], employee_id=ids['employee']).one()
        assert entry.date == ELEVEN_BACK
        assert entry.hours == Decimal('3')

    refreshed = client.post(
        '/payroll/spreadsheet/review',
        data={'period_start': ELEVEN_BACK.isoformat(), 'refresh_run_id': str(run_id)},
    )
    assert refreshed.status_code == 302


def test_save_past_month_redirects_back_to_that_month(env):
    _, client, ids = env
    saved = client.post('/payroll/spreadsheet', data=_form(ids['employee'], PAST_ALLOWED_MONTH, bonus='750.25'))
    assert saved.status_code == 302
    parsed = urlparse(saved.headers['Location'])
    assert parsed.path == '/payroll/spreadsheet'
    assert parse_qs(parsed.query) == {'period_start': [PAST_ALLOWED_MONTH.isoformat()]}

    followed = client.get(saved.headers['Location'])
    assert followed.status_code == 200
    parser = _FormInputs()
    parser.feed(followed.get_data(as_text=True))
    assert parser.values.get('period_start') == PAST_ALLOWED_MONTH.isoformat()
    assert Decimal(parser.values[f'emp_{ids["employee"]}_bonus']) == Decimal('750.25')


def test_save_current_month_redirects_to_current_month(env):
    _, client, ids = env
    saved = client.post('/payroll/spreadsheet', data=_form(ids['employee'], CURRENT_MONTH, bonus='250'))
    assert saved.status_code == 302
    assert urlparse(saved.headers['Location']).path == '/payroll/spreadsheet'
    followed = client.get(saved.headers['Location'])
    assert followed.status_code == 200
    assert _period_input(followed.get_data(as_text=True)) == CURRENT_MONTH.isoformat()


def test_parse_period_start_year_boundaries():
    from payroll_engine.services.worksheet import parse_period_start

    # Crossing one year boundary (March 2026 -> April 2025 is 11 back, March 2025 is 12 back)
    march_today = date(2026, 3, 15)
    assert parse_period_start('2025-04-01', today=march_today) == date(2025, 4, 1)
    assert parse_period_start(' 2026-03-01 ', today=march_today) == date(2026, 3, 1)
    with pytest.raises(ValueError, match='too old'):
        parse_period_start('2025-03-01', today=march_today)
    with pytest.raises(ValueError, match='Future'):
        parse_period_start('2026-04-01', today=march_today)

    # January boundary (Jan 2026 -> Feb 2025 is 11 back, Jan 2025 is 12 back)
    jan_today = date(2026, 1, 10)
    assert parse_period_start('2025-02-01', today=jan_today) == date(2025, 2, 1)
    with pytest.raises(ValueError, match='too old'):
        parse_period_start('2025-01-01', today=jan_today)

    # Non-string / non-canonical ISO formats
    with pytest.raises(ValueError, match='valid payroll month'):
        parse_period_start(None, today=march_today)
    with pytest.raises(ValueError, match='valid payroll month'):
        parse_period_start('2026-W01-1', today=march_today)
