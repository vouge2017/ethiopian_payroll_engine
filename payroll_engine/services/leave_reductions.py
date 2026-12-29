"""One shared approved-leave pay reduction calculation (issue #201).

Used by both the monthly worksheet review and CSV/upload approval so the two
paths cannot disagree. The statutory/conventional rules implemented here are
explicitly kept by issue #201:

* A "month" of sick pay is 30 days; daily rate is (basic + allowances) / 30.
* Days 1-30 of approved sick leave in the 12 months ending at the pay period
  end are full pay, days 31-90 half pay, days 91+ unpaid.
* Approved sick dates are counted once by calendar date, across months and
  across separate leaves, and never after the pay period end.
* The reduction comes off net pay; tax and pension are calculated on full pay.
"""

import calendar
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from payroll_engine.leave import DEFAULT_SICK_TIER_1_DAYS, DEFAULT_SICK_TIER_2_DAYS, LeaveType
from payroll_engine.models import Leave

Q = Decimal('0.01')


def twelve_month_window_start(period_end):
    """First date of the 12 months ending at ``period_end`` (inclusive end)."""
    previous_year = period_end.year - 1
    one_year_ago = period_end.replace(
        year=previous_year, day=min(period_end.day, calendar.monthrange(previous_year, period_end.month)[1])
    )
    return one_year_ago + timedelta(days=1)


def approved_leave_dates(company_id, employee_id, leave_type, start, end):
    """Sorted distinct calendar dates of approved ``leave_type`` in [start, end]."""
    if end < start:
        return []
    leaves = (
        Leave.query.filter(
            Leave.company_id == company_id,
            Leave.employee_id == employee_id,
            Leave.status == 'approved',
            Leave.leave_type == leave_type,
            Leave.start_date <= end,
            Leave.end_date >= start,
        )
        .order_by(Leave.start_date, Leave.id)
        .all()
    )
    dates = set()
    for leave in leaves:
        day = max(leave.start_date, start)
        last = min(leave.end_date, end)
        while day <= last:
            dates.add(day)
            day += timedelta(days=1)
    return sorted(dates)


def calculate_leave_reductions(employee, start, end, *, period_end=None):
    """Return ``(sick_reduction, unpaid_reduction)`` for [start, end].

    ``period_end`` closes the 12-month sick-day count and defaults to ``end``.
    Calling with the pay-period end as both ``end`` and ``period_end`` guarantees
    that no sick date after the pay period can affect the reduction. Each money
    total is quantized once with ROUND_HALF_UP.
    """
    period_end = period_end or end
    daily = (Decimal(str(employee.basic_salary)) + Decimal(str(employee.allowances))) / Decimal('30')
    window_start = twelve_month_window_start(period_end)
    full_days = DEFAULT_SICK_TIER_1_DAYS
    half_days = DEFAULT_SICK_TIER_2_DAYS

    sick = Decimal('0')
    for position, day in enumerate(
        approved_leave_dates(employee.company_id, employee.id, LeaveType.SICK, window_start, period_end), start=1
    ):
        if not (start <= day <= end):
            continue
        if position <= full_days:
            continue
        if position <= full_days + half_days:
            sick += daily / Decimal('2')
        else:
            sick += daily

    unpaid = daily * len(approved_leave_dates(employee.company_id, employee.id, LeaveType.UNPAID, start, end))
    return sick.quantize(Q, rounding=ROUND_HALF_UP), unpaid.quantize(Q, rounding=ROUND_HALF_UP)
