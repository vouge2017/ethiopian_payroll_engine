"""
Tests for Issue #139: spreadsheet overtime saved with today's date, not inside the payroll month being edited.

Required cases:
1. Edit a non-current month, enter hours, save: entry date lies inside that month and the review counts it (fails on main).
2. Save twice: exactly one spreadsheet entry for that employee/type/month.
3. Autosave: same result as save, also twice.
4. Current-month behaviour unchanged.
5. MIXED SOURCE: one employee-page entry (explicit date, via add_overtime) plus one spreadsheet entry,
   same employee, same month, same type. Run save twice and autosave twice. The explicit-date entry must
   still exist with its original date and hours after every run; only the spreadsheet's entry is replaced;
   the total counted by the review equals both.
6. Mixed source, other type (e.g. day vs night): entries of the other type untouched.
7. Hours set to 0 in the spreadsheet removes only the spreadsheet's entry, not the employee-page entry.
8. Explicit-date overtime unchanged.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from datetime import date
from decimal import Decimal
from unittest.mock import patch

import pytest

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'
os.environ['DB_ENCRYPTION_KEY'] = '0' * 64  # 32-byte hex


# A fixed "today" for deterministic tests
FIXED_TODAY = date(2026, 12, 15)  # Mid-December 2026
EDITED_MONTH = date(2026, 10, 1)  # October 2026 (non-current month)
EDITED_MONTH_END = date(2026, 10, 31)

# Deterministic date rule: spreadsheet entries use the first day of the edited month
SPREADSHEET_DETERMINISTIC_DATE = EDITED_MONTH


class FixedDate(date):
    """A date subclass that returns FIXED_TODAY for today()."""

    @classmethod
    def today(cls):
        return FIXED_TODAY


def form_data(employee_id, period_start, **changes):
    """Build form data for spreadsheet POST."""
    prefix = f'emp_{employee_id}_'
    data = {
        'emp_id': str(employee_id),
        'period_start': period_start.isoformat(),
        'action': 'calculate',
    }
    # Default all fields to 0
    for key in ('ot_day', 'ot_night', 'ot_holiday', 'ot_rest', 'absences', 'advance', 'bonus'):
        data[prefix + key] = '0'
    # Apply changes
    data.update({prefix + key: str(value) for key, value in changes.items()})
    return data


def review_ot_hours(ot):
    """Sum overtime hours by type from a list of {'hours': ..., 'type': ...} entries."""
    result = {}
    for entry in ot:
        result[entry['type']] = result.get(entry['type'], Decimal('0')) + Decimal(str(entry['hours']))
    return result


# =============================================================================
# TEST CASES - each test is self-contained with all imports inside
# =============================================================================


# Case 1: Edit a non-current month, enter hours, save: entry date lies inside
# that month and the review counts it (fails on main).
@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_non_current_month_save_entry_date_inside_month():
    """When editing a non-current month, overtime entry should be dated inside that month."""
    from payroll_engine import create_app, db
    from payroll_engine.models import Company, Employee, OvertimeEntry, TaxRule, User
    from payroll_engine.services.worksheet_review import calculate_rows

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['RATELIMIT_ENABLED'] = False
    with app.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='synthetic-test-rule',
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
        company = Company(name='TestCo')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='owner@test.invalid', role='owner')
        owner.set_password('Test1234!')
        db.session.add(owner)
        db.session.flush()
        employee = Employee(
            company_id=company.id,
            employee_id='E001',
            name='Test Employee',
            basic_salary=10000,
            allowances=2000,
            bank_or_telebirr='cbe:1000123456789',
            tin='1234567890',
        )
        db.session.add(employee)
        db.session.commit()
        company_id = company.id
        user_id = owner.id
        employee_id = employee.id

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id

    # Save overtime for October 2026 (non-current month)
    response = client.post('/payroll/spreadsheet', data=form_data(employee_id, EDITED_MONTH, ot_day='4'))
    assert response.status_code == 302

    # Check the entry date is inside the edited month (not today)
    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 1
    assert entries[0].date >= EDITED_MONTH
    assert entries[0].date <= EDITED_MONTH_END
    assert entries[0].date != FIXED_TODAY  # Not today's date!
    assert entries[0].hours == Decimal('4')

    # Review should count it
    with app.app_context():
        rows = calculate_rows(company_id, EDITED_MONTH)
        for row in rows:
            if row['employee_pk'] == employee_id:
                ot = row['worksheet_inputs']['overtime']
                review_ot = review_ot_hours(ot)
                break
    assert review_ot.get('day') == Decimal('4')


# Case 2: Save twice: exactly one spreadsheet entry for that employee/type/month.
@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_save_twice_one_entry():
    """Saving twice should result in exactly one spreadsheet entry per employee/type/month."""
    from payroll_engine import create_app, db
    from payroll_engine.models import Company, Employee, OvertimeEntry, TaxRule, User
    from payroll_engine.services.worksheet_review import calculate_rows

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['RATELIMIT_ENABLED'] = False
    with app.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='synthetic-test-rule',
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
        company = Company(name='TestCo')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='owner@test.invalid', role='owner')
        owner.set_password('Test1234!')
        db.session.add(owner)
        db.session.flush()
        employee = Employee(
            company_id=company.id,
            employee_id='E001',
            name='Test Employee',
            basic_salary=10000,
            allowances=2000,
            bank_or_telebirr='cbe:1000123456789',
            tin='1234567890',
        )
        db.session.add(employee)
        db.session.commit()
        company_id = company.id
        user_id = owner.id
        employee_id = employee.id

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id

    # First save
    response = client.post('/payroll/spreadsheet', data=form_data(employee_id, EDITED_MONTH, ot_day='4'))
    assert response.status_code == 302

    # Second save (same hours)
    response = client.post('/payroll/spreadsheet', data=form_data(employee_id, EDITED_MONTH, ot_day='4'))
    assert response.status_code == 302

    # Should have exactly one entry in the month
    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 1
    assert entries[0].hours == Decimal('4')

    # Review should count it once
    with app.app_context():
        rows = calculate_rows(company_id, EDITED_MONTH)
        for row in rows:
            if row['employee_pk'] == employee_id:
                ot = row['worksheet_inputs']['overtime']
                review_ot = review_ot_hours(ot)
                break
    assert review_ot.get('day') == Decimal('4')


# Case 3: Autosave: same result as save, also twice.
@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_autosave_twice_one_entry():
    """Autosaving twice should result in exactly one spreadsheet entry per employee/type/month."""
    from payroll_engine import create_app, db
    from payroll_engine.models import Company, Employee, OvertimeEntry, TaxRule, User
    from payroll_engine.services.worksheet_review import calculate_rows

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['RATELIMIT_ENABLED'] = False
    with app.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='synthetic-test-rule',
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
        company = Company(name='TestCo')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='owner@test.invalid', role='owner')
        owner.set_password('Test1234!')
        db.session.add(owner)
        db.session.flush()
        employee = Employee(
            company_id=company.id,
            employee_id='E001',
            name='Test Employee',
            basic_salary=10000,
            allowances=2000,
            bank_or_telebirr='cbe:1000123456789',
            tin='1234567890',
        )
        db.session.add(employee)
        db.session.commit()
        company_id = company.id
        user_id = owner.id
        employee_id = employee.id

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id

    # First autosave
    response = client.post('/payroll/spreadsheet/autosave', data=form_data(employee_id, EDITED_MONTH, ot_day='4'))
    assert response.status_code == 200

    # Second autosave (same hours)
    response = client.post('/payroll/spreadsheet/autosave', data=form_data(employee_id, EDITED_MONTH, ot_day='4'))
    assert response.status_code == 200

    # Should have exactly one entry in the month
    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 1
    assert entries[0].hours == Decimal('4')

    # Review should count it once
    with app.app_context():
        rows = calculate_rows(company_id, EDITED_MONTH)
        for row in rows:
            if row['employee_pk'] == employee_id:
                ot = row['worksheet_inputs']['overtime']
                review_ot = review_ot_hours(ot)
                break
    assert review_ot.get('day') == Decimal('4')


# Case 4: Current-month behaviour unchanged.
@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_current_month_behaviour_unchanged():
    """Current month (December 2026) should work as before, with entry dated inside the month."""
    from payroll_engine import create_app, db
    from payroll_engine.models import Company, Employee, OvertimeEntry, TaxRule, User
    from payroll_engine.services.worksheet_review import calculate_rows

    current_month = FIXED_TODAY.replace(day=1)
    current_month_end = date(2026, 12, 31)

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['RATELIMIT_ENABLED'] = False
    with app.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='synthetic-test-rule',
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
        company = Company(name='TestCo')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='owner@test.invalid', role='owner')
        owner.set_password('Test1234!')
        db.session.add(owner)
        db.session.flush()
        employee = Employee(
            company_id=company.id,
            employee_id='E001',
            name='Test Employee',
            basic_salary=10000,
            allowances=2000,
            bank_or_telebirr='cbe:1000123456789',
            tin='1234567890',
        )
        db.session.add(employee)
        db.session.commit()
        company_id = company.id
        user_id = owner.id
        employee_id = employee.id

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id

    # Save overtime for current month
    response = client.post('/payroll/spreadsheet', data=form_data(employee_id, current_month, ot_day='3'))
    assert response.status_code == 302

    # Entry should be inside current month
    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= current_month,
                OvertimeEntry.date <= current_month_end,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 1
    assert entries[0].date >= current_month
    assert entries[0].date <= current_month_end
    assert entries[0].hours == Decimal('3')

    # Review should count it
    with app.app_context():
        rows = calculate_rows(company_id, current_month)
        for row in rows:
            if row['employee_pk'] == employee_id:
                ot = row['worksheet_inputs']['overtime']
                review_ot = review_ot_hours(ot)
                break
    assert review_ot.get('day') == Decimal('3')


# Case 5: MIXED SOURCE - employee-page entry + spreadsheet entry, same employee, same month, same type.
# Run save twice and autosave twice. The explicit-date entry must still exist with its original date
# and hours after every run; only the spreadsheet's entry is replaced; the total counted by the
# review equals both.
@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_mixed_source_same_type_save_twice_autosave_twice():
    """Employee-page entry and spreadsheet entry should coexist; only spreadsheet entry replaced on re-save."""
    from payroll_engine import create_app, db
    from payroll_engine.models import Company, Employee, OvertimeEntry, TaxRule, User
    from payroll_engine.services.worksheet_review import calculate_rows

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['RATELIMIT_ENABLED'] = False
    with app.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='synthetic-test-rule',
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
        company = Company(name='TestCo')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='owner@test.invalid', role='owner')
        owner.set_password('Test1234!')
        db.session.add(owner)
        db.session.flush()
        employee = Employee(
            company_id=company.id,
            employee_id='E001',
            name='Test Employee',
            basic_salary=10000,
            allowances=2000,
            bank_or_telebirr='cbe:1000123456789',
            tin='1234567890',
        )
        db.session.add(employee)
        db.session.commit()
        company_id = company.id
        user_id = owner.id
        employee_id = employee.id

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id

    # Add employee-page entry (explicit date in the middle of October)
    explicit_date = date(2026, 10, 15)
    with app.app_context():
        entry = OvertimeEntry(
            company_id=company_id,
            employee_id=employee_id,
            date=explicit_date,
            hours=Decimal('5'),
            overtime_type='day',
        )
        db.session.add(entry)
        db.session.commit()

    # Verify employee-page entry exists
    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 1
    assert entries[0].date == explicit_date
    assert entries[0].hours == Decimal('5')

    # First spreadsheet save (4 hours day overtime)
    response = client.post('/payroll/spreadsheet', data=form_data(employee_id, EDITED_MONTH, ot_day='4'))
    assert response.status_code == 302

    # Both entries should exist
    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 2
    explicit_entry = next(e for e in entries if e.date == explicit_date)
    spreadsheet_entry = next(e for e in entries if e.date != explicit_date)
    assert explicit_entry.hours == Decimal('5')
    assert spreadsheet_entry.hours == Decimal('4')
    assert spreadsheet_entry.date == SPREADSHEET_DETERMINISTIC_DATE

    # Review should count BOTH (total 9 hours)
    with app.app_context():
        rows = calculate_rows(company_id, EDITED_MONTH)
        for row in rows:
            if row['employee_pk'] == employee_id:
                ot = row['worksheet_inputs']['overtime']
                review_ot = review_ot_hours(ot)
                break
    assert review_ot.get('day') == Decimal('9')

    # Second spreadsheet save (change to 6 hours)
    response = client.post('/payroll/spreadsheet', data=form_data(employee_id, EDITED_MONTH, ot_day='6'))
    assert response.status_code == 302

    # Employee-page entry unchanged, spreadsheet entry updated
    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 2
    explicit_entry = next(e for e in entries if e.date == explicit_date)
    spreadsheet_entry = next(e for e in entries if e.date != explicit_date)
    assert explicit_entry.hours == Decimal('5')
    assert explicit_entry.date == explicit_date
    assert spreadsheet_entry.hours == Decimal('6')
    assert spreadsheet_entry.date == SPREADSHEET_DETERMINISTIC_DATE

    # Review should count BOTH (total 11 hours)
    with app.app_context():
        rows = calculate_rows(company_id, EDITED_MONTH)
        for row in rows:
            if row['employee_pk'] == employee_id:
                ot = row['worksheet_inputs']['overtime']
                review_ot = review_ot_hours(ot)
                break
    assert review_ot.get('day') == Decimal('11')

    # First autosave (change to 2 hours)
    response = client.post('/payroll/spreadsheet/autosave', data=form_data(employee_id, EDITED_MONTH, ot_day='2'))
    assert response.status_code == 200

    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 2
    explicit_entry = next(e for e in entries if e.date == explicit_date)
    spreadsheet_entry = next(e for e in entries if e.date != explicit_date)
    assert explicit_entry.hours == Decimal('5')
    assert spreadsheet_entry.hours == Decimal('2')

    # Review should count BOTH (total 7 hours)
    with app.app_context():
        rows = calculate_rows(company_id, EDITED_MONTH)
        for row in rows:
            if row['employee_pk'] == employee_id:
                ot = row['worksheet_inputs']['overtime']
                review_ot = review_ot_hours(ot)
                break
    assert review_ot.get('day') == Decimal('7')

    # Second autosave (change to 8 hours)
    response = client.post('/payroll/spreadsheet/autosave', data=form_data(employee_id, EDITED_MONTH, ot_day='8'))
    assert response.status_code == 200

    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 2
    explicit_entry = next(e for e in entries if e.date == explicit_date)
    spreadsheet_entry = next(e for e in entries if e.date != explicit_date)
    assert explicit_entry.hours == Decimal('5')
    assert spreadsheet_entry.hours == Decimal('8')

    # Review should count BOTH (total 13 hours)
    with app.app_context():
        rows = calculate_rows(company_id, EDITED_MONTH)
        for row in rows:
            if row['employee_pk'] == employee_id:
                ot = row['worksheet_inputs']['overtime']
                review_ot = review_ot_hours(ot)
                break
    assert review_ot.get('day') == Decimal('13')


# Case 6: Mixed source, other type (e.g. day vs night): entries of the other type untouched.
@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_mixed_source_other_type_untouched():
    """Spreadsheet save for day overtime should not affect night overtime entries."""
    from payroll_engine import create_app, db
    from payroll_engine.models import Company, Employee, OvertimeEntry, TaxRule, User
    from payroll_engine.services.worksheet_review import calculate_rows

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['RATELIMIT_ENABLED'] = False
    with app.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='synthetic-test-rule',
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
        company = Company(name='TestCo')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='owner@test.invalid', role='owner')
        owner.set_password('Test1234!')
        db.session.add(owner)
        db.session.flush()
        employee = Employee(
            company_id=company.id,
            employee_id='E001',
            name='Test Employee',
            basic_salary=10000,
            allowances=2000,
            bank_or_telebirr='cbe:1000123456789',
            tin='1234567890',
        )
        db.session.add(employee)
        db.session.commit()
        company_id = company.id
        user_id = owner.id
        employee_id = employee.id

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id

    # Add employee-page night overtime entry
    explicit_date = date(2026, 10, 20)
    with app.app_context():
        entry = OvertimeEntry(
            company_id=company_id,
            employee_id=employee_id,
            date=explicit_date,
            hours=Decimal('3'),
            overtime_type='night',
        )
        db.session.add(entry)
        db.session.commit()

    # Add employee-page day overtime entry (different date)
    explicit_date_day = date(2026, 10, 10)
    with app.app_context():
        entry = OvertimeEntry(
            company_id=company_id,
            employee_id=employee_id,
            date=explicit_date_day,
            hours=Decimal('2'),
            overtime_type='day',
        )
        db.session.add(entry)
        db.session.commit()

    # Save spreadsheet day overtime (4 hours)
    response = client.post('/payroll/spreadsheet', data=form_data(employee_id, EDITED_MONTH, ot_day='4'))
    assert response.status_code == 302

    # Night entry should be untouched
    with app.app_context():
        night_entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='night',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(night_entries) == 1
    assert night_entries[0].date == explicit_date
    assert night_entries[0].hours == Decimal('3')

    # Day entries: employee-page + spreadsheet
    with app.app_context():
        day_entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(day_entries) == 2
    explicit_day = next(e for e in day_entries if e.date == explicit_date_day)
    spreadsheet_day = next(e for e in day_entries if e.date != explicit_date_day)
    assert explicit_day.hours == Decimal('2')
    assert spreadsheet_day.hours == Decimal('4')
    assert spreadsheet_day.date == SPREADSHEET_DETERMINISTIC_DATE

    # Review counts
    with app.app_context():
        rows = calculate_rows(company_id, EDITED_MONTH)
        for row in rows:
            if row['employee_pk'] == employee_id:
                ot = row['worksheet_inputs']['overtime']
                review_ot = review_ot_hours(ot)
                break
    assert review_ot.get('day') == Decimal('6')
    assert review_ot.get('night') == Decimal('3')


# Case 7: Hours set to 0 in the spreadsheet removes only the spreadsheet's entry,
# not the employee-page entry.
@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_zero_hours_removes_only_spreadsheet_entry():
    """Setting hours to 0 in spreadsheet should remove only the spreadsheet entry."""
    from payroll_engine import create_app, db
    from payroll_engine.models import Company, Employee, OvertimeEntry, TaxRule, User
    from payroll_engine.services.worksheet_review import calculate_rows

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['RATELIMIT_ENABLED'] = False
    with app.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='synthetic-test-rule',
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
        company = Company(name='TestCo')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='owner@test.invalid', role='owner')
        owner.set_password('Test1234!')
        db.session.add(owner)
        db.session.flush()
        employee = Employee(
            company_id=company.id,
            employee_id='E001',
            name='Test Employee',
            basic_salary=10000,
            allowances=2000,
            bank_or_telebirr='cbe:1000123456789',
            tin='1234567890',
        )
        db.session.add(employee)
        db.session.commit()
        company_id = company.id
        user_id = owner.id
        employee_id = employee.id

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id

    # Add employee-page entry
    explicit_date = date(2026, 10, 15)
    with app.app_context():
        entry = OvertimeEntry(
            company_id=company_id,
            employee_id=employee_id,
            date=explicit_date,
            hours=Decimal('5'),
            overtime_type='day',
        )
        db.session.add(entry)
        db.session.commit()

    # Add spreadsheet entry
    response = client.post('/payroll/spreadsheet', data=form_data(employee_id, EDITED_MONTH, ot_day='4'))
    assert response.status_code == 302

    # Both exist
    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 2

    # Set spreadsheet hours to 0
    response = client.post('/payroll/spreadsheet', data=form_data(employee_id, EDITED_MONTH, ot_day='0'))
    assert response.status_code == 302

    # Only employee-page entry remains
    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 1
    assert entries[0].date == explicit_date
    assert entries[0].hours == Decimal('5')

    # Review counts only employee-page entry
    with app.app_context():
        rows = calculate_rows(company_id, EDITED_MONTH)
        for row in rows:
            if row['employee_pk'] == employee_id:
                ot = row['worksheet_inputs']['overtime']
                review_ot = review_ot_hours(ot)
                break
    assert review_ot.get('day') == Decimal('5')


# Case 8: Explicit-date overtime unchanged.
@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_explicit_date_overtime_unchanged():
    """Employee-page explicit-date overtime should work independently of spreadsheet."""
    from payroll_engine import create_app, db
    from payroll_engine.models import Company, Employee, OvertimeEntry, TaxRule, User

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['RATELIMIT_ENABLED'] = False
    with app.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='synthetic-test-rule',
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
        company = Company(name='TestCo')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='owner@test.invalid', role='owner')
        owner.set_password('Test1234!')
        db.session.add(owner)
        db.session.flush()
        employee = Employee(
            company_id=company.id,
            employee_id='E001',
            name='Test Employee',
            basic_salary=10000,
            allowances=2000,
            bank_or_telebirr='cbe:1000123456789',
            tin='1234567890',
        )
        db.session.add(employee)
        db.session.commit()
        company_id = company.id
        user_id = owner.id
        employee_id = employee.id

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id

    # Add employee-page entry for a different month (November 2026)
    november_month = date(2026, 11, 1)
    november_end = date(2026, 11, 30)
    explicit_date = date(2026, 11, 10)
    with app.app_context():
        entry = OvertimeEntry(
            company_id=company_id,
            employee_id=employee_id,
            date=explicit_date,
            hours=Decimal('6'),
            overtime_type='day',
        )
        db.session.add(entry)
        db.session.commit()

    # Save spreadsheet for October (should not affect November entry)
    response = client.post('/payroll/spreadsheet', data=form_data(employee_id, EDITED_MONTH, ot_day='4'))
    assert response.status_code == 302

    # November entry unchanged
    with app.app_context():
        nov_entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= november_month,
                OvertimeEntry.date <= november_end,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(nov_entries) == 1
    assert nov_entries[0].date == explicit_date
    assert nov_entries[0].hours == Decimal('6')

    # October has spreadsheet entry
    with app.app_context():
        oct_entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(oct_entries) == 1
    assert oct_entries[0].date == SPREADSHEET_DETERMINISTIC_DATE
    assert oct_entries[0].hours == Decimal('4')


# Additional test: Same date conflict (employee-page entry on deterministic date)
@patch('payroll_engine.payroll_bp.date', FixedDate)
@patch('payroll_engine.services.worksheet.date', FixedDate)
@patch('payroll_engine.services.worksheet_review.date', FixedDate)
def test_same_date_conflict_behavior():
    """
    Test behavior when employee-page entry falls on the deterministic date.

    Current behavior (without schema change): the spreadsheet entry replaces the
    employee-page entry at the deterministic date. This is a known limitation
    documented in the issue. A schema change (source column) would be needed
    for perfect separation.
    """
    from payroll_engine import create_app, db
    from payroll_engine.models import Company, Employee, OvertimeEntry, TaxRule, User
    from payroll_engine.services.worksheet_review import calculate_rows

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    app.config['RATELIMIT_ENABLED'] = False
    with app.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='synthetic-test-rule',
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
        company = Company(name='TestCo')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='owner@test.invalid', role='owner')
        owner.set_password('Test1234!')
        db.session.add(owner)
        db.session.flush()
        employee = Employee(
            company_id=company.id,
            employee_id='E001',
            name='Test Employee',
            basic_salary=10000,
            allowances=2000,
            bank_or_telebirr='cbe:1000123456789',
            tin='1234567890',
        )
        db.session.add(employee)
        db.session.commit()
        company_id = company.id
        user_id = owner.id
        employee_id = employee.id

    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id

    # Add employee-page entry ON the deterministic date (first day of month)
    with app.app_context():
        entry = OvertimeEntry(
            company_id=company_id,
            employee_id=employee_id,
            date=SPREADSHEET_DETERMINISTIC_DATE,
            hours=Decimal('5'),
            overtime_type='day',
        )
        db.session.add(entry)
        db.session.commit()

    # Verify it exists
    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 1
    assert entries[0].date == SPREADSHEET_DETERMINISTIC_DATE
    assert entries[0].hours == Decimal('5')

    # Spreadsheet save (4 hours)
    response = client.post('/payroll/spreadsheet', data=form_data(employee_id, EDITED_MONTH, ot_day='4'))
    assert response.status_code == 302

    # Only one entry remains (spreadsheet replaced employee-page at deterministic date)
    with app.app_context():
        entries = (
            OvertimeEntry.query.filter_by(
                company_id=company_id,
                employee_id=employee_id,
                overtime_type='day',
            )
            .filter(
                OvertimeEntry.date >= EDITED_MONTH,
                OvertimeEntry.date <= EDITED_MONTH_END,
            )
            .order_by(OvertimeEntry.date)
            .all()
        )

    assert len(entries) == 1
    assert entries[0].date == SPREADSHEET_DETERMINISTIC_DATE
    assert entries[0].hours == Decimal('4')

    # Review counts only spreadsheet value
    with app.app_context():
        rows = calculate_rows(company_id, EDITED_MONTH)
        for row in rows:
            if row['employee_pk'] == employee_id:
                ot = row['worksheet_inputs']['overtime']
                review_ot = review_ot_hours(ot)
                break
    assert review_ot.get('day') == Decimal('4')


if __name__ == '__main__':
    pytest.main([__file__, '-v'])
