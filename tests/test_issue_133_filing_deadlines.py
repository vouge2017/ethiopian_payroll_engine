"""
Issue #133: PAYE and pension filing deadlines.

Verifies the deadline-month rule (UNCONFIRMED interim rule):
  - the salary month is the Ethiopian month containing the LAST day of the
    payroll period (period_end);
  - the deadline is the last day of that Ethiopian salary month plus 30 days;
  - a company override (fixed day of the next Gregorian month) wins and is
    labelled "set by your company";
  - statutory defaults are informational ("Confirm with your tax centre") and
    carry no hardcoded 10th or 25th.

These tests fail on origin/main (hardcoded day 25 / day 10 defaults, single
date basis) and pass on this branch.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from datetime import date

from payroll_engine.compliance import (
    DEFAULT_DISBURSEMENT_DAYS,
    DEFAULT_REMINDER_DAYS_BEFORE,
    FILING_DEADLINE_DAYS,
    FILING_TYPE_DEFAULTS,
    _resolve_deadline,
    compute_compliance_score,
    get_company_deadlines,
    get_deadline_for_type,
    get_upcoming_deadlines,
)
from payroll_engine.ethiopian_calendar import ethiopian_month_end_plus_days
from payroll_engine.i18n import get_string


class FakeCompany:
    """Minimal company mock for testing."""

    def __init__(self, deadlines=None):
        self.compliance_deadlines = deadlines


# ---------------------------------------------------------------
# Deadline month rule: last day of the period sets the salary month
# ---------------------------------------------------------------

def test_deadline_pagume_non_leap():
    """Pagume (5 days, 2018 % 4 != 3): Sep 10, 2026 is month end -> Oct 10, 2026."""
    dl = get_deadline_for_type(None, 'erca', date(2026, 9, 1), date(2026, 9, 10))
    assert dl == date(2026, 10, 10)
    assert dl == ethiopian_month_end_plus_days(date(2026, 9, 10), 30)


def test_deadline_pagume_leap():
    """Pagume 6 (leap, 2015 % 4 == 3): Sep 11, 2023 is month end -> Oct 11, 2023."""
    dl = get_deadline_for_type(None, 'pension', date(2023, 9, 1), date(2023, 9, 11))
    assert dl == date(2023, 10, 11)


def test_deadline_same_for_different_period_starts():
    """2026-12-01, 2026-12-15 and 2026-12-31 all end in Tahsas 2018 -> same deadline."""
    expected = date(2027, 2, 7)
    for start in (date(2026, 12, 1), date(2026, 12, 15), date(2026, 12, 31)):
        dl = get_deadline_for_type(None, 'erca', start, date(2026, 12, 31))
        assert dl == expected, f'start={start}: {dl} != {expected}'


# ---------------------------------------------------------------
# Company override wins and is labelled
# ---------------------------------------------------------------

def test_company_override_wins_and_is_labelled():
    company = FakeCompany({'erca': {'day': 15, 'enabled': True}})
    dl = get_deadline_for_type(company, 'erca', date(2026, 9, 10), date(2026, 9, 10))
    assert dl == date(2026, 10, 15)

    deadlines = get_company_deadlines(company)
    assert deadlines['erca']['override'] is True
    assert deadlines['erca']['day'] == 15


def test_company_no_override_not_labelled():
    company = FakeCompany({})
    deadlines = get_company_deadlines(company)
    assert deadlines['erca']['override'] is False
    assert deadlines['pension']['override'] is False


# ---------------------------------------------------------------
# Statutory default is informational only: note present, no binding
# ---------------------------------------------------------------

def test_confirm_with_tax_centre_note_present():
    note = get_string('confirm_with_tax_centre')
    assert 'Confirm with your tax centre' in note
    assert note.endswith('.')


def test_no_hardcoded_day_10_or_25_defaults():
    """Default filing types carry no static day-of-month (no 10th or 25th)."""
    for ftype in ('erca', 'pension', 'pssa'):
        assert 'day' not in FILING_TYPE_DEFAULTS[ftype], f'{ftype} has a hardcoded day'
    import payroll_engine.compliance as _c
    assert not hasattr(_c, 'DEFAULT_ERCA_FILING_DAY')
    assert not hasattr(_c, 'DEFAULT_PENSION_DEADLINE_DAY')
    assert FILING_DEADLINE_DAYS == 30


def test_statutory_not_a_binding_deadline():
    """Statutory defaults are not fed into scoring/reminders/overdue."""
    assert _resolve_deadline(None, 'pension', date(2026, 9, 10), date(2026, 9, 10)) is None
    assert _resolve_deadline(None, 'erca', date(2026, 9, 10), date(2026, 9, 10)) is None
    company = FakeCompany({'pension': {'day': 15, 'enabled': True}})
    assert _resolve_deadline(company, 'pension', date(2026, 9, 10), date(2026, 9, 10)) == date(2026, 10, 15)


def test_upcoming_deadlines_include_override_flag():
    deadlines = get_upcoming_deadlines(payroll_date='2026-09-10')
    assert deadlines['erca_deadline'] == '2026-10-10'
    assert deadlines['erca_override'] is False
    assert deadlines['pension_override'] is False


def test_disburse_default_days():
    assert DEFAULT_DISBURSEMENT_DAYS == 5
    assert DEFAULT_REMINDER_DAYS_BEFORE == 3
