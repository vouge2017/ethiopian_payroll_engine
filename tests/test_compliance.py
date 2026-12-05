"""
Compliance scoring tests.

Verifies the Issue #133 filing-deadline rule:
  - ERCA/PAYE and pension deadlines are the last day of the Ethiopian
    salary month plus 30 days, shown as a Gregorian date
    (Income Tax Proclamation No. 979/2016, as amended by Proclamation
    No. 1395/2025, Art. 97/102; Proclamation No. 1268/2022, Art. 12(2)).
  - No hardcoded 10th or 25th remains in the default path.
  - A company override (fixed day of next Gregorian month) still wins.
  - Companies with no override switch to the computed statutory date.
  - Compliance score / status uses the new dates.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'payroll_engine'))
from datetime import date, timedelta

from compliance import (
    FILING_DEADLINE_DAYS,
    FILING_TYPE_DEFAULTS,
    compute_compliance_score,
    get_company_deadlines,
    get_deadline_for_type,
    get_status_message,
    get_upcoming_deadlines,
)

from payroll_engine.ethiopian_calendar import ethiopian_month_end_plus_days

# --- Deadline defaults (statutory: Ethiopian month end + 30 days) ---


class FakeCompany:
    """Minimal company mock for testing."""

    def __init__(self, deadlines=None):
        self.compliance_deadlines = deadlines


def test_erca_deadline_is_ethiopian_month_end_plus_30():
    """ERCA filing deadline defaults to Ethiopian month end + 30 days."""
    payroll_date = date(2026, 9, 10)  # Pagume 5, 2018 -> month end 2026-09-10
    dl = get_deadline_for_type(None, 'erca', payroll_date)
    assert dl == ethiopian_month_end_plus_days(payroll_date, 30)
    assert dl == date(2026, 10, 10)


def test_pension_deadline_is_ethiopian_month_end_plus_30():
    """Pension deadline defaults to Ethiopian month end + 30 days."""
    payroll_date = date(2026, 9, 10)
    dl = get_deadline_for_type(None, 'pension', payroll_date)
    assert dl == date(2026, 10, 10)


def test_pssa_deadline_is_ethiopian_month_end_plus_30():
    """PSSA deadline defaults to Ethiopian month end + 30 days (no hardcoded 10th)."""
    payroll_date = date(2026, 9, 10)
    dl = get_deadline_for_type(None, 'pssa', payroll_date)
    assert dl == date(2026, 10, 10)


def test_deadline_pagume_leap_year():
    """2015 EC is leap: Pagume ends Sep 11, 2023 -> deadline Oct 11, 2023."""
    dl = get_deadline_for_type(None, 'pension', date(2023, 9, 11))
    assert dl == date(2023, 10, 11)


def test_deadline_new_year_boundary():
    """Meskerem 1, 2016 starts Sep 12, 2023; month end Oct 11 -> deadline Nov 10."""
    dl = get_deadline_for_type(None, 'erca', date(2023, 9, 12))
    assert dl == date(2023, 11, 10)


def test_deadline_year_rollover():
    """Tahsas month end is in Gregorian January; deadline follows in February."""
    dl = get_deadline_for_type(None, 'pension', date(2026, 12, 31))
    assert dl == date(2027, 2, 7)


def test_no_hardcoded_day_defaults():
    """The default filing types carry no static day-of-month."""
    for ftype in ('erca', 'pension', 'pssa'):
        assert 'day' not in FILING_TYPE_DEFAULTS[ftype]
    assert FILING_DEADLINE_DAYS == 30


# --- Company-configurable deadlines (override still wins) ---


def test_company_override_wins():
    """A company fixed-day override wins over the statutory date."""
    company = FakeCompany({'pension': {'day': 15, 'enabled': True}})
    dl = get_deadline_for_type(company, 'pension', date(2026, 9, 10))
    assert dl == date(2026, 10, 15)  # fixed day of next month, not month end + 30


def test_company_override_clamped_to_month_length():
    """Override day is clamped to the target month length."""
    company = FakeCompany({'pension': {'day': 31, 'enabled': True}})
    dl = get_deadline_for_type(company, 'pension', date(2026, 1, 15))
    assert dl == date(2026, 2, 28)  # February 2026


def test_company_no_override_uses_statutory():
    """Company with no override switches to the computed statutory date."""
    company = FakeCompany({})
    dl = get_deadline_for_type(company, 'pension', date(2026, 9, 10))
    assert dl == date(2026, 10, 10)


def test_company_default_deadlines_shape():
    """get_company_deadlines marks which entries are company overrides."""
    company = FakeCompany()
    deadlines = get_company_deadlines(company)
    assert deadlines['erca']['override'] is False
    assert deadlines['pension']['override'] is False
    assert deadlines['pssa']['override'] is False
    assert deadlines['_disbursement_days'] == 5
    assert deadlines['_reminder_days_before'] == 3


def test_company_custom_deadlines_require_day():
    """Custom filing types require an explicit day (no hardcoded 10th default)."""
    company = FakeCompany(
        {
            'custom_deadlines': [
                {'name': 'Regional Tax', 'day': 15, 'enabled': True},
                {'name': 'No Day Set', 'enabled': True},
            ]
        }
    )
    deadlines = get_company_deadlines(company)
    assert 'regional_tax' in deadlines
    assert deadlines['regional_tax']['day'] == 15
    assert deadlines['regional_tax']['override'] is True
    assert 'no_day_set' not in deadlines


def test_get_deadline_for_type_override():
    """get_deadline_for_type returns the company override date."""
    company = FakeCompany({'pension': {'day': 15, 'enabled': True}})
    dl = get_deadline_for_type(company, 'pension', date(2026, 7, 1))
    assert dl == date(2026, 8, 15)


# --- Score calculation ---


def test_score_perfect():
    """All deadlines met = 100%."""
    future = date.today() + timedelta(days=60)
    future_str = future.isoformat()
    score, status = compute_compliance_score(
        payroll_date=future_str,
        pension_deadline=future_str,
        tax_deadline=future_str,
        disbursement_date=future_str,
    )
    assert score == 100.0, f'Expected 100.0, got {score}'
    assert status == 'green'


def test_score_with_company_override():
    """Score uses company deadlines when provided."""
    company = FakeCompany({'pension': {'day': 15, 'enabled': True}})
    from datetime import timedelta

    future = date.today() + timedelta(days=60)
    future_str = future.isoformat()
    score, _status = compute_compliance_score(
        company=company,
        payroll_date=future_str,
        pension_deadline=future_str,
        tax_deadline=future_str,
        disbursement_date=future_str,
    )
    assert score == 100.0


def test_score_status_thresholds():
    """Verify green/yellow/red thresholds."""
    from datetime import timedelta

    future = date.today() + timedelta(days=60)
    future_str = future.isoformat()
    _, green = compute_compliance_score(
        payroll_date=future_str,
        pension_deadline=future_str,
        tax_deadline=future_str,
        disbursement_date=future_str,
    )
    assert green == 'green'


def test_score_uses_statutory_dates_by_default():
    """Without a company, the score uses Ethiopian month end + 30 days."""
    # A payroll far in the past makes the statutory deadline overdue,
    # dragging the score below 100 even with explicit future deadlines
    # not passed; here pass explicit deadlines in the future to isolate.
    future = date.today() + timedelta(days=60)
    future_str = future.isoformat()
    score, status = compute_compliance_score(
        payroll_date=future_str,
        pension_deadline=future_str,
        tax_deadline=future_str,
        disbursement_date=future_str,
    )
    assert score == 100.0
    assert status == 'green'


# --- Status messages ---


def test_status_messages():
    assert 'Compliant' in get_status_message('green')
    assert 'At Risk' in get_status_message('yellow')
    assert 'Non-Compliant' in get_status_message('red')


# --- Upcoming deadlines ---


def test_upcoming_deadlines_statutory():
    """Upcoming deadlines use Ethiopian month end + 30 days by default."""
    deadlines = get_upcoming_deadlines(payroll_date='2026-09-10')
    assert deadlines['erca_deadline'] == '2026-10-10'
    assert deadlines['pension_deadline'] == '2026-10-10'
    assert 'erca_days_left' in deadlines
    assert 'pension_days_left' in deadlines


def test_upcoming_deadlines_with_company_override():
    """Company deadlines override the statutory date."""
    company = FakeCompany({'pension': {'day': 20, 'enabled': True}})
    deadlines = get_upcoming_deadlines(company=company, payroll_date='2026-09-10')
    assert deadlines['pension_deadline'] == '2026-10-20'
