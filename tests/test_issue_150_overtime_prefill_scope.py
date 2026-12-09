"""Issue #150: spreadsheet prefill must match the rows the spreadsheet owns.

The spreadsheet save/delete scope is exactly the rows dated ``month_start``
(issue #139/#146).  The prefill must use the same scope, otherwise every
unedited save re-saves employee-page overtime rows as new spreadsheet rows and
grows the review total.

These tests use September 2026, a fresh synthetic month that is not the month
of any previously approved run (the approved synthetic run is November 2026).
"""

import os
import sys
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'
os.environ['DB_ENCRYPTION_KEY'] = '0' * 64  # 32-byte hex

from payroll_engine import create_app, db
from payroll_engine.models import (
    Company,
    Employee,
    OvertimeEntry,
    PayrollDraft,
    PayrollRun,
    TaxRule,
    User,
)
from payroll_engine.services.worksheet_review import calculate_rows

FRESH_MONTH = date(2026, 9, 1)
FRESH_MONTH_END = date(2026, 9, 30)
EMPLOYEE_PAGE_DATE = date(2026, 9, 15)
FIXED_TODAY = date(2026, 12, 15)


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


def _make_env(employee_page_day_hours=None):
    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['RATELIMIT_ENABLED'] = False
    with app.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='synthetic-issue-150-rule',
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
        company = Company(name='Fresh Synthetic Issue 150 Co')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='issue150-owner@example.invalid', role='owner')
        owner.set_password('Test1234!')
        db.session.add(owner)
        db.session.flush()
        employee = Employee(
            company_id=company.id,
            employee_id='E150',
            name='Issue 150 Employee',
            basic_salary=Decimal('10000'),
            allowances=Decimal('0'),
            bank_or_telebirr='cbe:1000123456789',
            tin='1234567890',
        )
        db.session.add(employee)
        db.session.flush()
        if employee_page_day_hours is not None:
            db.session.add(
                OvertimeEntry(
                    company_id=company.id,
                    employee_id=employee.id,
                    date=EMPLOYEE_PAGE_DATE,
                    hours=Decimal(str(employee_page_day_hours)),
                    overtime_type='day',
                )
            )
        db.session.commit()
        ids = {'company_id': company.id, 'user_id': owner.id, 'employee_id': employee.id}

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(ids['user_id'])
        session['_fresh'] = True
        session['active_company_id'] = ids['company_id']
    return app, client, ids


def _rendered_form(client, employee_id):
    """Read the spreadsheet as a browser would, returning every rendered input."""
    response = client.get('/payroll/spreadsheet', query_string={'period_start': FRESH_MONTH.isoformat()})
    assert response.status_code == 200, response.get_data(as_text=True)
    parser = _FormInputs()
    parser.feed(response.get_data(as_text=True))
    prefix = f'emp_{employee_id}_'
    data = {
        'action': 'calculate',
        'period_start': FRESH_MONTH.isoformat(),
        'emp_id': str(employee_id),
    }
    for name, value in parser.values.items():
        if name.startswith(prefix):
            data[name] = value
    return data


def _post_spreadsheet(client, data):
    response = client.post('/payroll/spreadsheet', data=data)
    assert response.status_code == 302, response.get_data(as_text=True)
    return response


def _review_day_and_gross(app, company_id, employee_id):
    with app.app_context():
        rows = calculate_rows(company_id, FRESH_MONTH)
        row = next(item for item in rows if item['employee_pk'] == employee_id)
        day = sum(
            (Decimal(str(entry['hours'])) for entry in row['worksheet_inputs']['overtime'] if entry['type'] == 'day'),
            Decimal('0'),
        )
        return day, Decimal(str(row['gross']))


def _draft_day_and_gross(app, company_id, employee_id):
    with app.app_context():
        run = PayrollRun.query.filter_by(
            company_id=company_id,
            run_date=FRESH_MONTH,
            source='spreadsheet',
            status='review',
        ).one()
        draft = PayrollDraft.query.filter_by(payroll_run_id=run.id, company_id=company_id).one()
        row = next(item for item in draft.employee_data if item['employee_pk'] == employee_id)
        day = sum(
            (Decimal(str(entry['hours'])) for entry in row['worksheet_inputs']['overtime'] if entry['type'] == 'day'),
            Decimal('0'),
        )
        return day, Decimal(str(row['gross']))


@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_unedited_spreadsheet_save_keeps_employee_page_overtime_once():
    """A GET -> unedited POST must not re-save the 15th's 2 hours as a new row."""
    app, client, ids = _make_env(employee_page_day_hours=Decimal('2'))
    employee_id = ids['employee_id']
    baseline_day, baseline_gross = _review_day_and_gross(app, ids['company_id'], employee_id)
    assert baseline_day == Decimal('2')

    data = _rendered_form(client, employee_id)
    rendered = data[f'emp_{employee_id}_ot_day']
    _post_spreadsheet(client, data)

    after_day, after_gross = _review_day_and_gross(app, ids['company_id'], employee_id)
    assert after_day == Decimal('2'), (
        f'rendered ot_day={rendered!r}; review Day OT={after_day}; expected 2 '
        '(the 15th employee-page row must not be re-saved)'
    )
    assert after_gross == baseline_gross, (
        f'rendered ot_day={rendered!r}; gross {after_gross} != baseline {baseline_gross}'
    )
    assert Decimal(rendered) == Decimal('0'), (
        f'spreadsheet prefill must show only spreadsheet-owned rows, got {rendered!r}'
    )


@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_edited_spreadsheet_then_unedited_saves_stay_at_six_hours():
    """Employee-page 2h + spreadsheet 4h must stay 6h through repeated unedited saves."""
    app, client, ids = _make_env(employee_page_day_hours=Decimal('2'))
    employee_id = ids['employee_id']
    field = f'emp_{employee_id}_ot_day'

    # First unedited round trip, exactly as a browser would save the prefilled form.
    _post_spreadsheet(client, _rendered_form(client, employee_id))

    # Enter 4h in the spreadsheet and save.
    data = _rendered_form(client, employee_id)
    data[field] = '4'
    _post_spreadsheet(client, data)
    day_after_edit, _ = _review_day_and_gross(app, ids['company_id'], employee_id)
    assert day_after_edit == Decimal('6')

    # Two more unedited GET -> POST cycles using exactly the rendered values.
    cycles = []
    for _ in range(2):
        data = _rendered_form(client, employee_id)
        rendered = data[field]
        _post_spreadsheet(client, data)
        day, _ = _review_day_and_gross(app, ids['company_id'], employee_id)
        cycles.append((rendered, day))

    assert [day for _, day in cycles] == [Decimal('6'), Decimal('6')], (
        f'spreadsheet-owned prefill cycles: {cycles}; expected rendered 4 -> review 6 each '
        '(employee-page 2 + spreadsheet 4)'
    )


@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_autosave_keeps_overtime_and_gross_stable_in_open_review():
    """Repeated autosaves of the rendered values must not grow the open review."""
    app, client, ids = _make_env(employee_page_day_hours=Decimal('2'))
    employee_id = ids['employee_id']
    field = f'emp_{employee_id}_ot_day'

    baseline_day, baseline_gross = _review_day_and_gross(app, ids['company_id'], employee_id)
    assert baseline_day == Decimal('2')

    response = client.post('/payroll/spreadsheet/review', data={'period_start': FRESH_MONTH.isoformat()})
    assert response.status_code == 302, response.get_data(as_text=True)
    draft_day, draft_gross = _draft_day_and_gross(app, ids['company_id'], employee_id)
    assert (draft_day, draft_gross) == (baseline_day, baseline_gross)

    cycles = []
    for cycle in range(1, 4):
        data = _rendered_form(client, employee_id)
        rendered = data[field]
        response = client.post('/payroll/spreadsheet/autosave', data=data)
        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.get_json()['status'] == 'ok'
        day, gross = _draft_day_and_gross(app, ids['company_id'], employee_id)
        cycles.append({'cycle': cycle, 'rendered': rendered, 'day': str(day), 'gross': str(gross)})
        assert (day, gross) == (Decimal('2'), baseline_gross), (
            f'autosave cycle {cycle}: rendered={rendered!r}, review day={day}, gross={gross}; '
            f'expected day=2, gross={baseline_gross}; cycles={cycles}'
        )


@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_spreadsheet_only_employee_stays_stable_over_three_saves():
    """Guard: spreadsheet-only hours and gross stay unchanged across three saves."""
    app, client, ids = _make_env()
    employee_id = ids['employee_id']
    field = f'emp_{employee_id}_ot_day'

    data = _rendered_form(client, employee_id)
    data[field] = '3'
    _post_spreadsheet(client, data)
    baseline_day, baseline_gross = _review_day_and_gross(app, ids['company_id'], employee_id)
    assert baseline_day == Decimal('3')

    cycles = []
    for _ in range(3):
        data = _rendered_form(client, employee_id)
        rendered = data[field]
        _post_spreadsheet(client, data)
        day, gross = _review_day_and_gross(app, ids['company_id'], employee_id)
        cycles.append((rendered, day, gross))

    assert all(day == Decimal('3') and gross == baseline_gross for _, day, gross in cycles), (
        f'spreadsheet-only cycles: {cycles}; expected day=3 and gross={baseline_gross} each'
    )
