"""Regression tests for Issue #211: worksheet advances belong to the worksheet month.

A saved advance must be shown, deducted and replaced on re-save in the selected
worksheet month only. Rows left by the old writer with effective_date > end_date
must never be shown/prefilled or mutated, and a read-only query lists them.

All tests freeze date.today() so they never expire with the calendar.
"""

import os
import re
import sys
from datetime import date
from decimal import Decimal
from html.parser import HTMLParser

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'
os.environ['DB_ENCRYPTION_KEY'] = '0' * 64  # 32-byte hex

from payroll_engine import create_app, db
from payroll_engine.models import Company, Employee, PayrollDraft, PayrollRun, TaxRule, User
from payroll_engine.models_payroll_elements import PayItemType, PayrollItemAssignment
from payroll_engine.services.worksheet_review import calculate_rows

FIXED_TODAY = date(2026, 12, 15)
CURRENT_MONTH = date(2026, 12, 1)
PAST_MONTH = date(2026, 10, 1)
PREVIOUS_MONTH = date(2026, 11, 1)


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
                version_name='synthetic-issue-211-rule',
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
        company = Company(name='Issue 211 Synthetic Co')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='owner-211@example.invalid', role='owner')
        owner.set_password('Synthetic1!')
        employee = Employee(
            company_id=company.id,
            employee_id='E211',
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
        'period_start': period_start.isoformat(),
        'action': 'calculate',
    }
    for key in ('ot_day', 'ot_night', 'ot_holiday', 'ot_rest', 'absences', 'advance', 'bonus'):
        data[prefix + key] = '0'
    data.update({prefix + key: str(val) for key, val in changes.items()})
    return data


def _save(client, ids, month, **changes):
    return client.post('/payroll/spreadsheet', data=_form(ids['employee'], month, **changes))


def _autosave(client, ids, month, **changes):
    return client.post('/payroll/spreadsheet/autosave', data=_form(ids['employee'], month, **changes))


def _worksheet(client, month):
    response = client.get('/payroll/spreadsheet', query_string={'period_start': month.isoformat()})
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    parser = _FormInputs()
    parser.feed(html)
    return html, parser.values


def _advance_rows(app, company_id):
    with app.app_context():
        rows = (
            PayrollItemAssignment.query.join(PayItemType, PayrollItemAssignment.pay_item_type_id == PayItemType.id)
            .filter(
                PayrollItemAssignment.company_id == company_id,
                PayItemType.company_id == company_id,
                PayItemType.key == 'advance',
            )
            .order_by(PayrollItemAssignment.id)
            .all()
        )
        return [
            {
                'id': row.id,
                'employee_id': row.employee_id,
                'amount': row.fixed_amount,
                'effective_date': row.effective_date,
                'end_date': row.end_date,
                'is_active': row.is_active,
            }
            for row in rows
        ]


def _active_advance_rows(app, company_id):
    return [row for row in _advance_rows(app, company_id) if row['is_active']]


def _baseline_net(app, company_id, month):
    with app.app_context():
        rows = calculate_rows(company_id, month)
        return Decimal(str(rows[0]['net'])), Decimal(str(rows[0]['total_deductions']))


def _review_draft(app, company_id, month):
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=company_id, run_date=month).one()
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run.id).one()
        return run, draft.employee_data[0]


def _employee_card(html, employee_name):
    cards = re.findall(r'<section class="monthly-employee"[^>]*>(.*?)</section>', html, re.S)
    return next(card for card in cards if employee_name in card)


def _assert_advance_effective_month(row, month):
    expected_end = date(month.year + (month.month == 12), (month.month % 12) + 1, 1)
    expected_end = date.fromordinal(expected_end.toordinal() - 1)
    assert row['effective_date'] == month
    assert row['end_date'] == expected_end


def test_past_month_save_shows_advance_net_and_review_draft_in_that_month(env):
    app, client, ids = env
    baseline_net, baseline_deductions = _baseline_net(app, ids['company'], PAST_MONTH)
    assert baseline_deductions == Decimal('0')

    response = _save(client, ids, PAST_MONTH, advance='3000')
    assert response.status_code == 302

    rows = _active_advance_rows(app, ids['company'])
    assert len(rows) == 1
    assert rows[0]['amount'] == Decimal('3000.00')
    _assert_advance_effective_month(rows[0], PAST_MONTH)

    html, inputs = _worksheet(client, PAST_MONTH)
    assert Decimal(inputs[f'emp_{ids["employee"]}_advance']) == Decimal('3000')
    expected_net = baseline_net - Decimal('3000.00')
    assert f'{expected_net:,.2f}' in _employee_card(html, 'Synthetic Employee')

    reviewed = client.post('/payroll/spreadsheet/review', data={'period_start': PAST_MONTH.isoformat()})
    assert reviewed.status_code == 302
    run, draft_row = _review_draft(app, ids['company'], PAST_MONTH)
    assert run.run_date == PAST_MONTH
    assert Decimal(str(draft_row['net'])) == expected_net
    assert Decimal(str(draft_row['total_deductions'])) == Decimal('3000.00')
    assert any(
        detail.get('type') == 'advance' and Decimal(str(detail['amount'])) == Decimal('3000.00')
        for detail in draft_row['deduction_details']
    )


def test_past_month_autosave_shows_and_deducts_advance_in_that_month(env):
    app, client, ids = env
    baseline_net, _ = _baseline_net(app, ids['company'], PAST_MONTH)

    response = _autosave(client, ids, PAST_MONTH, advance='3000')
    assert response.status_code == 200
    assert response.get_json()['status'] == 'ok'

    rows = _active_advance_rows(app, ids['company'])
    assert len(rows) == 1
    assert rows[0]['amount'] == Decimal('3000.00')
    _assert_advance_effective_month(rows[0], PAST_MONTH)

    html, inputs = _worksheet(client, PAST_MONTH)
    assert Decimal(inputs[f'emp_{ids["employee"]}_advance']) == Decimal('3000')
    expected_net = baseline_net - Decimal('3000.00')
    assert f'{expected_net:,.2f}' in _employee_card(html, 'Synthetic Employee')

    with app.app_context():
        calculated = calculate_rows(ids['company'], PAST_MONTH)[0]
        assert Decimal(str(calculated['net'])) == expected_net
        assert Decimal(str(calculated['total_deductions'])) == Decimal('3000.00')


def test_saving_past_month_changes_nothing_in_current_month(env):
    app, client, ids = env
    baseline_net, _ = _baseline_net(app, ids['company'], CURRENT_MONTH)
    before_current = _worksheet(client, CURRENT_MONTH)[1]
    assert Decimal(before_current[f'emp_{ids["employee"]}_advance']) == Decimal('0')
    assert _active_advance_rows(app, ids['company']) == []

    assert _save(client, ids, PAST_MONTH, advance='3000').status_code == 302

    # The current month shows and deducts nothing; the past-month row stays in
    # the past month.
    html, current_inputs = _worksheet(client, CURRENT_MONTH)
    assert Decimal(current_inputs[f'emp_{ids["employee"]}_advance']) == Decimal('0')
    assert f'{baseline_net:,.2f}' in _employee_card(html, 'Synthetic Employee')
    with app.app_context():
        current_calc = calculate_rows(ids['company'], CURRENT_MONTH)[0]
        assert Decimal(str(current_calc['net'])) == baseline_net
        assert Decimal(str(current_calc['total_deductions'])) == Decimal('0')

    # Saving the current month (with the rendered advance of 0) must not pick
    # the past-month advance up.
    assert (
        _save(client, ids, CURRENT_MONTH, advance=current_inputs[f'emp_{ids["employee"]}_advance']).status_code == 302
    )
    after_html, after_inputs = _worksheet(client, CURRENT_MONTH)
    assert Decimal(after_inputs[f'emp_{ids["employee"]}_advance']) == Decimal('0')
    assert f'{baseline_net:,.2f}' in _employee_card(after_html, 'Synthetic Employee')
    with app.app_context():
        after_calc = calculate_rows(ids['company'], CURRENT_MONTH)[0]
        assert Decimal(str(after_calc['net'])) == baseline_net
        assert Decimal(str(after_calc['total_deductions'])) == Decimal('0')

    active = _active_advance_rows(app, ids['company'])
    assert len(active) == 1
    _assert_advance_effective_month(active[0], PAST_MONTH)


def test_existing_current_month_advance_is_unchanged_by_past_month_save(env):
    app, client, ids = env
    assert _save(client, ids, CURRENT_MONTH, advance='400').status_code == 302
    current_before = _active_advance_rows(app, ids['company'])
    assert len(current_before) == 1
    _assert_advance_effective_month(current_before[0], CURRENT_MONTH)

    assert _save(client, ids, PAST_MONTH, advance='3000').status_code == 302

    current_after = [row for row in _active_advance_rows(app, ids['company']) if row['effective_date'] == CURRENT_MONTH]
    assert current_after == current_before
    current_html, current_inputs = _worksheet(client, CURRENT_MONTH)
    assert Decimal(current_inputs[f'emp_{ids["employee"]}_advance']) == Decimal('400')
    with app.app_context():
        current_calc = calculate_rows(ids['company'], CURRENT_MONTH)[0]
        assert Decimal(str(current_calc['total_deductions'])) == Decimal('400')
        current_net = Decimal(str(current_calc['net']))
    assert f'{current_net:,.2f}' in _employee_card(current_html, 'Synthetic Employee')


def test_saving_past_month_twice_leaves_one_active_advance_row(env):
    app, client, ids = env
    assert _save(client, ids, PAST_MONTH, advance='3000').status_code == 302
    assert _save(client, ids, PAST_MONTH, advance='2500').status_code == 302

    active = _active_advance_rows(app, ids['company'])
    assert len(active) == 1
    assert active[0]['amount'] == Decimal('2500.00')
    _assert_advance_effective_month(active[0], PAST_MONTH)
    assert len(_advance_rows(app, ids['company'])) == 2  # retired row kept for audit

    inputs = _worksheet(client, PAST_MONTH)[1]
    assert Decimal(inputs[f'emp_{ids["employee"]}_advance']) == Decimal('2500')


def test_autosave_past_month_twice_leaves_one_active_advance_row(env):
    app, client, ids = env
    assert _autosave(client, ids, PAST_MONTH, advance='3000').status_code == 200
    response = _autosave(client, ids, PAST_MONTH, advance='2500')
    assert response.status_code == 200
    assert response.get_json()['status'] == 'ok'

    active = _active_advance_rows(app, ids['company'])
    assert len(active) == 1
    assert active[0]['amount'] == Decimal('2500.00')
    _assert_advance_effective_month(active[0], PAST_MONTH)


def test_current_month_behaviour_is_unchanged(env):
    app, client, ids = env
    baseline_net, _ = _baseline_net(app, ids['company'], CURRENT_MONTH)

    assert _save(client, ids, CURRENT_MONTH, advance='500').status_code == 302
    html, inputs = _worksheet(client, CURRENT_MONTH)
    assert Decimal(inputs[f'emp_{ids["employee"]}_advance']) == Decimal('500')
    expected_net = baseline_net - Decimal('500.00')
    assert f'{expected_net:,.2f}' in _employee_card(html, 'Synthetic Employee')

    with app.app_context():
        calculated = calculate_rows(ids['company'], CURRENT_MONTH)[0]
        assert Decimal(str(calculated['net'])) == expected_net
        assert Decimal(str(calculated['total_deductions'])) == Decimal('500.00')
        # A current-month advance does not leak back into an earlier month.
        previous = calculate_rows(ids['company'], PREVIOUS_MONTH)[0]
        assert Decimal(str(previous['total_deductions'])) == Decimal('0')

    reviewed = client.post('/payroll/spreadsheet/review', data={'period_start': CURRENT_MONTH.isoformat()})
    assert reviewed.status_code == 302
    _run, draft_row = _review_draft(app, ids['company'], CURRENT_MONTH)
    assert Decimal(str(draft_row['net'])) == expected_net
    assert Decimal(str(draft_row['total_deductions'])) == Decimal('500.00')

    assert _autosave(client, ids, CURRENT_MONTH, advance='700').status_code == 200
    active = _active_advance_rows(app, ids['company'])
    assert len(active) == 1
    assert active[0]['amount'] == Decimal('700.00')
    assert Decimal(_worksheet(client, CURRENT_MONTH)[1][f'emp_{ids["employee"]}_advance']) == Decimal('700')


def _insert_invalid_advance(app, company_id, employee_id, **overrides):
    with app.app_context():
        item = PayItemType.query.filter_by(company_id=company_id, key='advance').first()
        if item is None:
            from payroll_engine.catalog import seed_company_catalog

            seed_company_catalog(company_id, commit=False)
            db.session.flush()
            item = PayItemType.query.filter_by(company_id=company_id, key='advance').first()
        values = {
            'company_id': company_id,
            'employee_id': employee_id,
            'pay_item_type_id': item.id,
            'fixed_amount': Decimal('3000.00'),
            'tracking_mode': 'date_bounded',
            'effective_date': date(2026, 12, 15),
            'end_date': date(2026, 10, 31),
            'is_active': True,
        }
        values.update(overrides)
        row = PayrollItemAssignment(**values)
        db.session.add(row)
        db.session.commit()
        return row.id


def test_existing_invalid_rows_are_never_shown_or_mutated(env):
    app, client, ids = env
    invalid_id = _insert_invalid_advance(app, ids['company'], ids['employee'])
    before = _advance_rows(app, ids['company'])
    assert [row['id'] for row in before] == [invalid_id]
    baseline_net, _ = _baseline_net(app, ids['company'], CURRENT_MONTH)

    for month in (PAST_MONTH, PREVIOUS_MONTH, CURRENT_MONTH):
        html, inputs = _worksheet(client, month)
        assert Decimal(inputs[f'emp_{ids["employee"]}_advance']) == Decimal('0')
        expected_net, _ = _baseline_net(app, ids['company'], month)
        assert f'{expected_net:,.2f}' in _employee_card(html, 'Synthetic Employee')
        with app.app_context():
            calculated = calculate_rows(ids['company'], month)[0]
            assert Decimal(str(calculated['net'])) == expected_net
            assert Decimal(str(calculated['total_deductions'])) == Decimal('0')

    # Saving the current month (and another month) must not touch the invalid row.
    assert _save(client, ids, CURRENT_MONTH, advance='0').status_code == 302
    assert _save(client, ids, PAST_MONTH, advance='200').status_code == 302
    after = _advance_rows(app, ids['company'])
    invalid_after = [row for row in after if row['id'] == invalid_id]
    assert invalid_after == before
    assert invalid_after[0]['is_active'] is True
    assert invalid_after[0]['effective_date'] == date(2026, 12, 15)
    assert invalid_after[0]['end_date'] == date(2026, 10, 31)
    assert Decimal(str(invalid_after[0]['amount'])) == Decimal('3000.00')

    # The valid past-month row is deducted; the invalid row still is not.
    with app.app_context():
        past = calculate_rows(ids['company'], PAST_MONTH)[0]
        assert Decimal(str(past['total_deductions'])) == Decimal('200.00')
        current = calculate_rows(ids['company'], CURRENT_MONTH)[0]
        assert Decimal(str(current['total_deductions'])) == Decimal('0')
        assert Decimal(str(current['net'])) == baseline_net


def test_read_only_query_lists_invalid_advance_rows(env):
    from payroll_engine.services.worksheet import list_invalid_advance_assignments

    app, client, ids = env
    invalid_id = _insert_invalid_advance(app, ids['company'], ids['employee'])
    # A valid advance row must not be listed.
    assert _save(client, ids, PAST_MONTH, advance='250').status_code == 302
    # Another company's invalid row must not be listed.
    with app.app_context():
        other = Company(name='Other Issue 211 Co')
        db.session.add(other)
        db.session.flush()
        other_employee = Employee(
            company_id=other.id,
            employee_id='OTHER211',
            name='Other Employee',
            basic_salary=Decimal('8000.00'),
            allowances=Decimal('0.00'),
            bank_or_telebirr='cbe:1000123456790',
            tin='1234567891',
            start_date=date(2020, 1, 1),
        )
        db.session.add(other_employee)
        db.session.commit()
        other_company_id = other.id
        other_employee_id = other_employee.id
    _insert_invalid_advance(app, other_company_id, other_employee_id, effective_date=date(2027, 2, 10))

    before = _advance_rows(app, ids['company'])
    with app.app_context():
        rows = list_invalid_advance_assignments(ids['company'])
    assert [row['id'] for row in rows] == [invalid_id]
    assert rows[0]['company_id'] == ids['company']
    assert rows[0]['employee_id'] == ids['employee']
    assert rows[0]['effective_date'] == date(2026, 12, 15)
    assert rows[0]['end_date'] == date(2026, 10, 31)
    assert rows[0]['is_active'] is True
    assert Decimal(str(rows[0]['fixed_amount'])) == Decimal('3000.00')
    # Reading the listing changes nothing.
    assert _advance_rows(app, ids['company']) == before


def test_cli_query_lists_invalid_advance_rows_without_writes(env):
    app, _client, ids = env
    invalid_id = _insert_invalid_advance(app, ids['company'], ids['employee'])
    before = _advance_rows(app, ids['company'])

    result = app.test_cli_runner().invoke(args=['list-invalid-advances', '--company-id', str(ids['company'])])
    assert result.exit_code == 0, result.output
    assert f'assignment {invalid_id}' in result.output
    assert 'E211' in result.output
    assert 'effective 2026-12-15 end 2026-10-31' in result.output
    assert _advance_rows(app, ids['company']) == before
