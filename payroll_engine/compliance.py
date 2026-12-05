"""
Compliance Scoring Module

Evaluates payroll compliance based on company-configurable deadlines.

Statutory filing defaults (no hardcoded day-of-month):
  - ERCA tax filing (PAYE): last day of the Ethiopian salary month + 30 days,
    shown as a Gregorian date (Income Tax Proclamation No. 979/2016, as
    amended by Proclamation No. 1395/2025; Art. 97, renumbered Art. 102).
  - Pension remittance: last day of the Ethiopian salary month + 30 days,
    shown as a Gregorian date (Proclamation No. 1268/2022, Art. 12(2)).
  - Disbursement: 5 days after Gregorian month end.

Companies can override ERCA/pension/PSSA/custom deadlines via
Company.compliance_deadlines (a fixed day of the next Gregorian month).
An override wins over the statutory date and is labelled "set by your company".
Companies with no override switch to the computed statutory date.

Score: 0-100 (percentage of deadlines met on time)
Status: 'green' (>=80), 'yellow' (50-79), 'red' (<50)
"""

import calendar
from datetime import date, datetime, timedelta

from payroll_engine.ethiopian_calendar import ethiopian_month_end_plus_days

# Sensible defaults — companies override via Company.compliance_deadlines
DEFAULT_DISBURSEMENT_DAYS = 5
DEFAULT_REMINDER_DAYS_BEFORE = 3

# Statutory filing window: last day of the Ethiopian salary month + N days.
FILING_DEADLINE_DAYS = 30


def period_bounds(on_or_after: date) -> tuple[date, date]:
    """Return (period_start, period_end) for the calendar month containing the date.

    ``period_end`` is the last day of the month — the basis for the Issue #133
    salary-month rule (the Ethiopian month containing the LAST day of the
    period sets the deadline).
    """
    start = date(on_or_after.year, on_or_after.month, 1)
    last_day = calendar.monthrange(on_or_after.year, on_or_after.month)[1]
    end = date(on_or_after.year, on_or_after.month, last_day)
    return start, end


# All known filing types with their defaults. The deadline itself is computed
# (Ethiopian month end + 30 days); no hardcoded day-of-month remains here.
FILING_TYPE_DEFAULTS = {
    'erca': {
        'label': 'ERCA Tax Filing',
        'label_am': 'የERCA ግብር ማስገቢያ',
        'enabled': True,
    },
    'pension': {
        'label': 'Pension Remittance',
        'label_am': 'የጡረታ መዋጮ',
        'enabled': True,
    },
    'pssa': {
        'label': 'PSSA Contribution',
        'label_am': 'የPSSA መዋጮ',
        'enabled': True,
    },
}


def get_company_deadlines(company) -> dict:
    """Get effective deadlines for a company.

    Merges company-specific overrides with defaults.
    Returns dict of filing_type -> {label, label_am, day, enabled, override}.
    `day` is only present when the company set an override (`override=True`);
    otherwise the statutory date (Ethiopian month end + 30 days) is used.
    """
    stored = company.compliance_deadlines if company and company.compliance_deadlines else {}
    result = {}

    for ftype, defaults in FILING_TYPE_DEFAULTS.items():
        cfg = stored.get(ftype, {})
        override_day = cfg.get('day')
        result[ftype] = {
            'label': cfg.get('label', defaults['label']),
            'label_am': cfg.get('label_am', defaults['label_am']),
            'day': override_day,
            'enabled': cfg.get('enabled', defaults['enabled']),
            'override': override_day is not None,
        }

    # Add custom filing types from company config (an explicit day is required)
    for custom in stored.get('custom_deadlines', []):
        ftype = custom.get('name', '').lower().replace(' ', '_')
        day = custom.get('day')
        if not ftype or day is None or ftype in result:
            continue
        result[ftype] = {
            'label': custom.get('name', ftype),
            'label_am': custom.get('label_am', ''),
            'day': day,
            'enabled': custom.get('enabled', True),
            'override': True,
        }

    # Disbursement and reminder settings
    result['_disbursement_days'] = stored.get('disbursement_days', DEFAULT_DISBURSEMENT_DAYS)
    result['_reminder_days_before'] = stored.get('reminder_days_before', DEFAULT_REMINDER_DAYS_BEFORE)

    return result


def get_deadline_for_type(company, filing_type: str, period_start: date, period_end: date | None = None) -> date | None:
    """Get the deadline date for a specific filing type.

    Interim rule (UNCONFIRMED): the salary month is the Ethiopian month
    containing the LAST day of the payroll period (``period_end``). The
    statutory deadline is the last day of that Ethiopian salary month plus
    ``FILING_DEADLINE_DAYS`` (30) days, shown as a Gregorian date
    (Income Tax Proclamation No. 979/2016, as amended by Proclamation
    No. 1395/2025; Art. 97, renumbered Art. 102; Proclamation No. 1268/2022,
    Art. 12(2)).

    A company override (fixed day of the next Gregorian month after
    ``period_end``) wins over the statutory date.

    Args:
        company: Company model instance
        filing_type: 'erca', 'pension', 'pssa', or custom type
        period_start: First day of the payroll period
        period_end: Last day of the payroll period (defaults to period_start)

    Returns:
        Deadline date, or None if filing type not found/disabled.
        A company override (fixed day of next Gregorian month) wins;
        otherwise the statutory date is the last day of the Ethiopian
        salary month plus 30 days, shown as a Gregorian date.
    """
    if period_end is None:
        period_end = period_start
    if period_end is None:
        return None

    deadlines = get_company_deadlines(company) if company else {}
    cfg = deadlines.get(filing_type)

    if cfg is not None and not cfg.get('enabled', True):
        return None

    # Company override wins: fixed day of the next Gregorian month.
    if cfg and cfg.get('override') and cfg.get('day'):
        day = cfg['day']
        if period_end.month == 12:
            target_month = 1
            target_year = period_end.year + 1
        else:
            target_month = period_end.month + 1
            target_year = period_end.year

        max_day = calendar.monthrange(target_year, target_month)[1]
        actual_day = min(day, max_day)

        return date(target_year, target_month, actual_day)

    # Statutory default: last day of the Ethiopian salary month plus 30 days,
    # shown as a Gregorian date. Applies to ERCA/PAYE and pension alike.
    return ethiopian_month_end_plus_days(period_end, FILING_DEADLINE_DAYS)


def _days_late(deadline: date, actual: date) -> int:
    """Return number of days past the deadline (0 if on time or early)."""
    delta = (actual - deadline).days
    return max(0, delta)


def compute_compliance_score(
    company=None,
    payroll_date: str | None = None,
    period_start: date | None = None,
    period_end: date | None = None,
    pension_deadline: str | None = None,
    tax_deadline: str | None = None,
    disbursement_date: str | None = None,
) -> tuple[float, str]:
    """
    Compute a compliance score based on deadline adherence.

    Company override dates keep current behaviour. Statutory defaults are
    informational only and are NOT fed into the compliance score.

    Args:
        company: Company instance (reads deadlines from company config)
        payroll_date: Date payroll was processed (YYYY-MM-DD), defaults to today
        period_start: First day of the payroll period
        period_end: Last day of the payroll period (basis for the salary-month rule)
        pension_deadline: Override pension deadline (YYYY-MM-DD)
        tax_deadline: Override tax deadline (YYYY-MM-DD)
        disbursement_date: Date disbursement was made (YYYY-MM-DD), defaults to today

    Returns:
        Tuple of (score: float, status: str)
    """
    today = date.today()

    # Period end is the basis for the salary-month deadline rule.
    if period_end is not None:
        payroll_dt = period_end
    else:
        try:
            payroll_dt = datetime.strptime(payroll_date, '%Y-%m-%d').date() if payroll_date else today
        except (ValueError, TypeError):
            payroll_dt = today

    deadlines = get_company_deadlines(company) if company else {}

    # Pension deadline — binding only when the company set an override.
    if pension_deadline:
        try:
            pension_dl = datetime.strptime(pension_deadline, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            pension_dl = _resolve_deadline(company, 'pension', payroll_dt, payroll_dt)
    else:
        pension_dl = _resolve_deadline(company, 'pension', payroll_dt, payroll_dt)

    # ERCA tax filing deadline — binding only when the company set an override.
    if tax_deadline:
        try:
            tax_dl = datetime.strptime(tax_deadline, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            tax_dl = _resolve_deadline(company, 'erca', payroll_dt, payroll_dt)
    else:
        tax_dl = _resolve_deadline(company, 'erca', payroll_dt, payroll_dt)

    # Disbursement date (fixed rule: N days after Gregorian month end).
    if disbursement_date:
        try:
            disb_dt = datetime.strptime(disbursement_date, '%Y-%m-%d').date()
        except (ValueError, TypeError):
            disb_dt = today
    else:
        disb_dt = today

    # Score only binding deadlines; statutory defaults are excluded.
    scores: list[float] = []
    weights: list[float] = []
    if pension_dl is not None:
        scores.append(_deadline_score(pension_dl, today))
        weights.append(0.4)
    if tax_dl is not None:
        scores.append(_deadline_score(tax_dl, today))
        weights.append(0.4)
    scores.append(
        _disbursement_score(payroll_dt, disb_dt, deadlines.get('_disbursement_days', DEFAULT_DISBURSEMENT_DAYS))
    )
    weights.append(0.2)

    total_weight = sum(weights)
    total_score = sum(s * w for s, w in zip(scores, weights, strict=False)) / total_weight if total_weight else 100.0
    total_score = round(min(100.0, max(0.0, total_score)), 1)

    status = _status_from_score(total_score)
    return total_score, status


def _resolve_deadline(company, filing_type: str, period_start: date, period_end: date | None = None) -> date | None:
    """Resolve the binding deadline for scoring/reminders/overdue.

    Company override dates keep current behaviour. Statutory defaults are
    informational only (shown with "Confirm with your tax centre") and are
    NOT fed into the compliance score, overdue status, push notifications or
    scheduled reminders.

    Returns None when the company has not set an override for the filing type.
    """
    deadlines = get_company_deadlines(company) if company else {}
    cfg = deadlines.get(filing_type)
    if cfg is None or not cfg.get('override'):
        return None
    return get_deadline_for_type(company, filing_type, period_start, period_end)


def _deadline_score(deadline: date, actual: date) -> float:
    """Score 100 if deadline not yet passed or met on time. Deduct 10/day late."""
    days_late = _days_late(deadline, actual)
    return max(0.0, 100.0 - days_late * 10.0)


def _disbursement_score(payroll_date: date, disbursement_date: date, days_after: int = 5) -> float:
    """Score based on disbursement within N days of month end."""
    if payroll_date.month == 12:
        month_end = date(payroll_date.year + 1, 1, 1)
    else:
        month_end = date(payroll_date.year, payroll_date.month + 1, 1)
    deadline = month_end + timedelta(days=days_after)
    days_late = _days_late(deadline, disbursement_date)
    return max(0.0, 100.0 - days_late * 10.0)


def _status_from_score(score: float) -> str:
    if score >= 80:
        return 'green'
    elif score >= 50:
        return 'yellow'
    else:
        return 'red'


def get_status_message(status: str) -> str:
    messages = {
        'green': 'Compliant / ተገቢ — All deadlines met or on track.',
        'yellow': 'At Risk / አደጋ ላይ — Some deadlines approaching or recently missed.',
        'red': 'Non-Compliant / ሕግን ያላከበረ — Multiple deadlines missed. Action required.',
    }
    return messages.get(status, 'Unknown / ያልታወቀ')


def get_upcoming_deadlines(
    company=None, payroll_date: str | None = None, period_start: date | None = None, period_end: date | None = None
) -> dict:
    """Get upcoming compliance deadlines for display on dashboard.

    Returns dict with deadline dates, days remaining, status color and an
    ``override`` flag for each enabled filing type. Company override dates
    keep current behaviour (binding: scored, overdue, reminders). Statutory
    defaults are returned for display only (shown with "Confirm with your tax
    centre") and are NOT binding.

    Args:
        company: Company instance
        payroll_date: Date payroll was processed (YYYY-MM-DD), defaults to today
        period_start: First day of the payroll period
        period_end: Last day of the payroll period (basis for the salary-month rule)
    """
    today = date.today()
    if period_end is not None:
        payroll_dt = period_end
    else:
        try:
            payroll_dt = datetime.strptime(payroll_date, '%Y-%m-%d').date() if payroll_date else today
        except (ValueError, TypeError):
            payroll_dt = today

    deadlines = get_company_deadlines(company) if company else {}

    def _status(days_left):
        if days_left < 0:
            return 'danger'
        elif days_left <= 3:
            return 'warning'
        return 'success'

    result = {}

    # Built-in filing types
    for ftype in ['erca', 'pension', 'pssa']:
        cfg = deadlines.get(ftype, FILING_TYPE_DEFAULTS.get(ftype, {}))
        if not cfg.get('enabled', True):
            continue

        dl = get_deadline_for_type(company, ftype, payroll_dt, payroll_dt)
        if dl is None:
            continue
        days_left = (dl - today).days

        result[f'{ftype}_deadline'] = dl.isoformat()
        result[f'{ftype}_days_left'] = days_left
        result[f'{ftype}_status'] = _status(days_left)
        result[f'{ftype}_override'] = bool(cfg.get('override'))
        result[f'{ftype}_label'] = cfg.get('label', ftype.upper())

    # Disbursement (fixed rule: N days after Gregorian month end)
    disb_days = deadlines.get('_disbursement_days', DEFAULT_DISBURSEMENT_DAYS)
    if payroll_dt.month == 12:
        month_end = date(payroll_dt.year + 1, 1, 1)
    else:
        month_end = date(payroll_dt.year, payroll_dt.month + 1, 1)
    disb_dl = month_end + timedelta(days=disb_days)
    disb_days_left = (disb_dl - today).days
    result['disbursement_deadline'] = disb_dl.isoformat()
    result['disbursement_days_left'] = disb_days_left
    result['disbursement_status'] = _status(disb_days_left)
    result['disbursement_override'] = True
    result['disbursement_label'] = 'Disbursement'

    # Custom filing types
    for ftype, cfg in deadlines.items():
        if ftype.startswith('_') or ftype in ('erca', 'pension', 'pssa'):
            continue
        if not cfg.get('enabled', True):
            continue
        dl = get_deadline_for_type(company, ftype, payroll_dt, payroll_dt)
        if dl:
            days_left = (dl - today).days
            result[f'{ftype}_deadline'] = dl.isoformat()
            result[f'{ftype}_days_left'] = days_left
            result[f'{ftype}_status'] = _status(days_left)
            result[f'{ftype}_override'] = bool(cfg.get('override'))
            result[f'{ftype}_label'] = cfg.get('label', ftype.upper())

    return result


def get_reminder_candidates(company=None, days_before: int | None = None) -> list:
    """Get filing types that need reminders sent.

    Returns list of dicts: [{filing_type, label, deadline, days_left}, ...]
    for any deadline within the reminder window.
    """
    if days_before is None:
        deadlines = get_company_deadlines(company) if company else {}
        days_before = deadlines.get('_reminder_days_before', DEFAULT_REMINDER_DAYS_BEFORE)

    upcoming = get_upcoming_deadlines(company)
    reminders = []

    deadlines_cfg = get_company_deadlines(company) if company else {}

    for key, value in upcoming.items():
        if not key.endswith('_days_left'):
            continue
        ftype = key.replace('_days_left', '')
        days_left = value

        # Statutory defaults are informational only — no reminders for them.
        if not upcoming.get(f'{ftype}_override'):
            continue

        if 0 < days_left <= days_before:
            cfg = deadlines_cfg.get(ftype, FILING_TYPE_DEFAULTS.get(ftype, {}))
            reminders.append(
                {
                    'filing_type': ftype,
                    'label': cfg.get('label', ftype.upper()),
                    'label_am': cfg.get('label_am', ''),
                    'deadline': upcoming.get(f'{ftype}_deadline'),
                    'days_left': days_left,
                }
            )

    return reminders
