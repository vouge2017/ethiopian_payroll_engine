"""
Single entry point for payroll calculation.

This is THE ONLY ALLOWED WAY to calculate payroll.
It enforces the deduction order: Gross → Pension → Taxable → Tax → Net.

Why this exists:
    The deduction order is app-enforced so all monthly paths tax the same way.
    PAYE is on gross taxable pay before the 7% pension (Income Tax Proc.
    979/2016; RC-38000-01 closed); it is controlled by
    constants.PENSION_DEDUCTED_BEFORE_TAX, not independently hard-coded here.

Usage:
    from payroll_engine.payroll import calculate_payroll
    result = calculate_payroll(basic_salary=10000, allowances=2000)
"""

import calendar
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from payroll_engine import constants as _constants
from payroll_engine.overtime import calculate_total_overtime
from payroll_engine.pension import employee_pension, employer_pension
from payroll_engine.tax import calculate_tax, explain_tax_amharic

Q = Decimal('0.01')


def _D(value) -> Decimal:
    """Safely convert any numeric type to Decimal.

    Non-finite values (NaN, Infinity) raise ValueError: money must be finite.
    """
    if isinstance(value, Decimal):
        d = value
    else:
        try:
            d = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return Decimal('0')
    if not d.is_finite():
        raise ValueError(f'Money value must be finite, got: {d}')
    return d


def calculate_prorated_salary(monthly_salary, start_date, end_date=None) -> Decimal:
    """
    Prorate salary for partial-month employment.

    Ethiopian convention: 30 days/month. If an employee starts mid-month,
    they're paid for the days worked.

    Formula: (monthly_salary / 30) × days_worked

    Args:
        monthly_salary: Full monthly salary (basic or allowances)
        start_date: Employment start date (date or YYYY-MM-DD string)
        end_date: End of pay period (defaults to last day of start_date's month)

    Returns:
        Prorated salary amount in ETB, as Decimal
    """
    from datetime import date as _date
    from datetime import datetime as _dt

    monthly_salary = _D(monthly_salary)
    if monthly_salary <= 0:
        return Decimal('0')

    if isinstance(start_date, str):
        start_date = _dt.strptime(start_date, '%Y-%m-%d').date()
    if isinstance(end_date, str):
        end_date = _dt.strptime(end_date, '%Y-%m-%d').date()

    if end_date is None:
        # Default to last day of start_date's month
        if start_date.month == 12:
            end_date = _date(start_date.year + 1, 1, 1) - _date.resolution
        else:
            end_date = _date(start_date.year, start_date.month + 1, 1) - _date.resolution

    if end_date < start_date:
        return Decimal('0')

    # Days worked = end_date - start_date + 1 (inclusive)
    days_worked = (end_date - start_date).days + 1
    days_in_month = 30  # Ethiopian convention

    # A complete calendar month counts as a complete pay month — a
    # 28/29-day February worked in full is a full salary, not 28/30.
    month_days = calendar.monthrange(end_date.year, end_date.month)[1]
    if month_days < days_in_month:
        days_in_month = month_days

    if days_worked >= days_in_month:
        return monthly_salary  # Full month, no proration needed

    prorated = (monthly_salary / Decimal(str(days_in_month))) * Decimal(str(days_worked))
    return prorated.quantize(Q, rounding=ROUND_HALF_UP)


def calculate_daily_worker_payroll(daily_rate, days_worked, for_date=None) -> dict:
    """
    Calculate payroll for a daily-paid worker.

    Daily workers:
    - Paid: daily_rate × days_worked
    - No pension deduction (not covered by pension law)
    - Tax calculated on gross (no pension deduction first)
    - No allowances

    Args:
        daily_rate: Daily pay rate in ETB
        days_worked: Number of days worked in the month

    Returns:
        Same dict structure as calculate_payroll
    """
    daily_rate = _D(daily_rate)
    days_worked = _D(days_worked)

    if daily_rate < 0:
        raise ValueError(f'daily_rate cannot be negative: {daily_rate}')
    if days_worked < 0:
        days_worked = Decimal('0')

    from payroll_engine.pension import _get_rates
    from payroll_engine.tax import _get_brackets_and_relief

    _get_brackets_and_relief(for_date)
    _get_rates(for_date)

    gross = (daily_rate * days_worked).quantize(Q, rounding=ROUND_HALF_UP)

    # No pension for daily workers
    emp_pen = Decimal('0')
    empr_pen = Decimal('0')

    # Tax on full gross — INTENTIONAL EXCEPTION, not controlled by
    # PENSION_DEDUCTED_BEFORE_TAX: daily workers have no pension deduction,
    # so there is nothing to subtract (this is not the RC-38000-01 rule).
    taxable = gross
    tax = calculate_tax(taxable, for_date)

    net = gross - tax

    return {
        'gross': gross,
        'taxable': taxable.quantize(Q, rounding=ROUND_HALF_UP),
        'tax': tax,
        'pension_employee': emp_pen,
        'pension_employer': empr_pen,
        'net_before_deductions': net.quantize(Q, rounding=ROUND_HALF_UP),
        'sick_leave_reduction': Decimal('0'),
        'total_deductions': Decimal('0'),
        'deduction_details': [],
        'net': net.quantize(Q, rounding=ROUND_HALF_UP),
        'tax_explanation': explain_tax_amharic(taxable, for_date),
        'overtime_pay': Decimal('0'),
        'overtime_total_hours': Decimal('0'),
        'overtime_result': None,
        'exempt_allowances': Decimal('0'),
        'taxable_allowances': Decimal('0'),
        'allowance_details': [],
    }


def calculate_payroll(
    basic_salary,
    allowances=Decimal('0'),
    overtime_entries: list | None = None,
    for_date=None,
    deductions: list | None = None,
    allowance_records: list | None = None,
    sick_leave_reduction: Decimal = Decimal('0'),
) -> dict:
    """
    Calculate complete payroll for one employee.

    Enforces deduction order:
        Gross (basic + allowances + overtime)
        → Subtract pension (7% of basic ONLY — not affected by overtime)
        → Calculate exempt allowances (transport cap, hardship, etc.)
        → Apply sick leave reduction (if employee exceeded tier 1)
        → Calculate tax on remainder
        → Subtract tax
        → Apply post-tax deductions (cost-sharing, court orders, etc.)
        = Net pay

    Args:
        basic_salary: Monthly basic salary in ETB
        allowances: Monthly allowances in ETB (default 0) — used if no allowance_records
        overtime_entries: List of dicts with 'hours' and 'type' keys (optional)
        for_date: Optional date for rule versioning
        deductions: List of EmployeeDeduction objects (optional, applied post-tax)
        allowance_records: List of EmployeeAllowance objects (optional, for exemption calculation)
        sick_leave_reduction: Amount to deduct for sick leave pay reduction (optional)
            When employee exceeds 30 sick days, pay drops to 50%. This is the reduction amount.

    Returns:
        Dict with: gross, taxable, tax, pension_employee, pension_employer,
                   net, tax_explanation, overtime_pay, overtime_total_hours,
                   total_deductions, deduction_details, exempt_allowances, taxable_allowances,
                   sick_leave_reduction

    Raises:
        ValueError: If basic_salary is negative
    """
    basic_salary = _D(basic_salary)
    allowances = _D(allowances)

    if basic_salary < 0:
        raise ValueError(f'basic_salary cannot be negative: {basic_salary}')
    if allowances < 0:
        raise ValueError(f'allowances cannot be negative: {allowances}')

    from payroll_engine.pension import _get_rates
    from payroll_engine.tax import _get_brackets_and_relief

    _get_brackets_and_relief(for_date)
    _get_rates(for_date)

    # Step 1: Calculate allowance breakdown with exemptions
    exempt_allowances = Decimal('0')
    taxable_allowances = Decimal('0')
    allowance_details = []

    if allowance_records:
        for record in allowance_records:
            if not record.is_active:
                continue
            exempt_amount = record.calculated_exempt_amount
            taxable_amount = record.taxable_amount
            exempt_allowances += exempt_amount
            taxable_allowances += taxable_amount
            allowance_details.append(
                {
                    'type': record.allowance_type,
                    'type_label': record.type_label,
                    'amount': record.amount,
                    'exempt': exempt_amount,
                    'taxable': taxable_amount,
                    'tax_treatment': record.tax_treatment,
                }
            )
        total_allowances = exempt_allowances + taxable_allowances
    else:
        # Fallback: treat all allowances as taxable (backward compatibility)
        total_allowances = allowances
        taxable_allowances = allowances
        exempt_allowances = Decimal('0')

    # Step 2: Base gross
    base_gross = basic_salary + total_allowances

    # Step 3: Overtime (added to gross BEFORE tax)
    overtime_pay = Decimal('0')
    overtime_total_hours = Decimal('0')
    overtime_result = None
    if overtime_entries:
        overtime_result = calculate_total_overtime(basic_salary, overtime_entries)
        overtime_pay = overtime_result['total_pay']
        overtime_total_hours = overtime_result['total_hours']

    # Step 4: Total gross (including overtime)
    gross = base_gross + overtime_pay

    # Step 5: Pension. Whether it reduces taxable income is controlled by
    # PENSION_DEDUCTED_BEFORE_TAX (RC-38000-01; default False = PAYE on gross).
    # Pension is on basic salary ONLY, not affected by overtime or allowances
    emp_pen = employee_pension(basic_salary, for_date)
    empr_pen = employer_pension(basic_salary, for_date)

    # Step 6: Taxable = Gross − Pension − Exempt Allowances.
    # Timing controlled by PENSION_DEDUCTED_BEFORE_TAX (RC-38000-01):
    # when the constant is False, pension no longer reduces taxable income
    # (it is still deducted from pay).
    pension_tax_adjustment = emp_pen if _constants.PENSION_DEDUCTED_BEFORE_TAX else Decimal('0')
    taxable = gross - pension_tax_adjustment - exempt_allowances
    taxable = max(Decimal('0'), taxable)  # Cannot be negative

    # Step 7: Tax on taxable amount
    tax = calculate_tax(taxable, for_date)

    # Step 8: Net before post-tax deductions
    net_before_deductions = gross - tax - emp_pen

    # Step 9: Post-tax deductions (cost-sharing, court orders, penalties, loans)
    total_deductions = Decimal('0')
    deduction_details = []
    if deductions:
        for ded in deductions:
            if not ded.is_active:
                continue
            ded_amount = ded.calculate_deduction(net_before_deductions)
            if ded_amount > 0:
                total_deductions += ded_amount
                deduction_details.append(
                    {
                        'id': ded.id,
                        'type': ded.deduction_type,
                        'type_label': ded.type_label,
                        'label': ded.label,
                        'amount': ded_amount,
                        'remaining_balance': ded.remaining_balance,
                        'warning': ded.warning_message,
                    }
                )

    # Step 10: Apply sick leave reduction (if employee exceeded tier 1)
    sick_leave_reduction = _D(sick_leave_reduction)
    net_after_sick = net_before_deductions - sick_leave_reduction
    net_after_sick = max(Decimal('0'), net_after_sick)  # Cannot go below zero

    # Step 11: Final net = Net after sick reduction - post-tax deductions
    # NOTE: net can go negative here when post-tax deductions exceed pay.
    # Approval-time validation BLOCKs negative net (validation.py), keeps
    # the approval path safe; draft previews may show a negative estimate.
    net = net_after_sick - total_deductions

    # Step 12: Tax explanation (bilingual)
    tax_explanation = explain_tax_amharic(taxable, for_date)

    return {
        'gross': gross.quantize(Q, rounding=ROUND_HALF_UP),
        'taxable': taxable.quantize(Q, rounding=ROUND_HALF_UP),
        'tax': tax,
        'pension_employee': emp_pen,
        'pension_employer': empr_pen,
        'net_before_deductions': net_before_deductions.quantize(Q, rounding=ROUND_HALF_UP),
        'sick_leave_reduction': sick_leave_reduction.quantize(Q, rounding=ROUND_HALF_UP),
        'total_deductions': total_deductions.quantize(Q, rounding=ROUND_HALF_UP),
        'deduction_details': deduction_details,
        'net': net.quantize(Q, rounding=ROUND_HALF_UP),
        'tax_explanation': tax_explanation,
        'overtime_pay': overtime_pay,
        'overtime_total_hours': overtime_total_hours,
        'overtime_result': overtime_result,
        'exempt_allowances': exempt_allowances.quantize(Q, rounding=ROUND_HALF_UP),
        'taxable_allowances': taxable_allowances.quantize(Q, rounding=ROUND_HALF_UP),
        'allowance_details': allowance_details,
    }


def _pension_reduced_taxable(result: dict, gross: Decimal, pension: Decimal, exempt: Decimal) -> bool:
    """Whether the employee pension reduced taxable income for this result.

    1. An explicit ``pension_deducted_before_tax`` flag on the result wins
       (engines record the rule they applied).
    2. Otherwise, when a stored taxable figure exists, infer it from the
       numbers: pension reduced taxable income if gross − exempt − taxable
       covers the pension.
    3. Only a bare result with no taxable figure falls back to today's
       constants.PENSION_DEDUCTED_BEFORE_TAX.
    """
    if 'pension_deducted_before_tax' in result and result['pension_deducted_before_tax'] is not None:
        return bool(result['pension_deducted_before_tax'])
    if pension <= 0:
        return False
    raw_taxable = result.get('taxable')
    if raw_taxable not in (None, ''):
        taxable = _D(raw_taxable)
        if taxable > 0:
            return (gross - exempt - taxable) >= pension - Q
    return bool(_constants.PENSION_DEDUCTED_BEFORE_TAX)


def generate_calculation_flow(result: dict) -> dict:
    """Generate a step-by-step calculation flow from payroll result.

    Returns a dict with:
        steps: list of {label, amount, note, is_deduction} dicts
        effective_tax_rate: Decimal (percentage)
        pension_savings: Decimal — how much employee saves from pension-before-tax
        summary: plain-language one-liner
    """
    from payroll_engine.tax import calculate_tax

    gross = _D(result.get('gross', 0))
    pension = _D(result.get('pension_employee', 0))
    exempt = _D(result.get('exempt_allowances', 0))
    taxable = _D(result.get('taxable', 0))
    tax = _D(result.get('tax', 0))
    net = _D(result.get('net', 0))

    # Which PAYE timing produced these numbers? Prefer what the result itself
    # says (stored/approved figures), never today's setting, so a locked
    # payslip regenerated after the rule changed is still explained the way
    # it was calculated. Only a bare result with no taxable figure falls back
    # to PENSION_DEDUCTED_BEFORE_TAX.
    before_tax = _pension_reduced_taxable(result, gross, pension, exempt)

    # --- INTENTIONAL EXCEPTION, not controlled by PENSION_DEDUCTED_BEFORE_TAX:
    # this branch deliberately computes the tax WITHOUT the pension deduction
    # to explain the tax saving; when pension did not reduce taxable income
    # the savings are zero.
    from datetime import date

    rule_date = date.fromisoformat(result['calculation_date']) if result.get('calculation_date') else None
    tax_without_pension = calculate_tax(gross - exempt, rule_date)
    pension_savings = (tax_without_pension - tax) if before_tax else Decimal('0')
    if pension_savings < 0:
        pension_savings = Decimal('0')

    steps = [
        {
            'label': 'Gross Salary',
            'amount': gross,
            'note': 'Basic + Allowances + Overtime',
            'is_deduction': False,
            'icon': '💰',
        },
        {
            'label': 'Employee Pension (7%)',
            'amount': pension,
            'note': (
                '7% of basic salary, deducted before PAYE — legacy rule (RC-38000-01)'
                if before_tax
                else '7% of basic salary, deducted from pay; it does not reduce taxable income '
                '(Income Tax Proclamation No. 979/2016, as amended by Proclamation No. 1395/2025)'
            ),
            'is_deduction': True,
            'icon': '🏦',
        },
    ]

    if exempt > 0:
        steps.append(
            {
                'label': 'Exempt Allowances',
                'amount': exempt,
                'note': 'Tax-free allowances (transport cap, hardship, etc.)',
                'is_deduction': True,
                'icon': '📋',
            }
        )

    steps.append(
        {
            'label': 'Taxable Income',
            'amount': taxable,
            'note': 'Gross − Pension − Exempt Allowances' if before_tax else 'Gross − Exempt Allowances',
            'is_deduction': False,
            'icon': '📊',
            'is_highlight': True,
        }
    )

    steps.append(
        {
            'label': 'Income Tax',
            'amount': tax,
            'note': 'Progressive brackets (Proclamation 1395/2025)',
            'is_deduction': True,
            'icon': '🏛️',
        }
    )

    # Show pension savings if meaningful
    if pension_savings > 0 and pension > 0:
        steps.append(
            {
                'label': 'Pension Tax Savings',
                'amount': pension_savings,
                'note': f'You save this much because pension is deducted before PAYE — '
                f'legacy rule, not current law (RC-38000-01). '
                f'Without it, tax would be ETB {tax_without_pension:,.2f}',
                'is_deduction': False,
                'icon': '💡',
                'is_highlight': True,
            }
        )

    for key, label in (
        ('sick_leave_reduction', 'Sick leave reduction'),
        ('unpaid_leave_reduction', 'Unpaid days deduction'),
        ('total_deductions', 'Other payroll deductions'),
    ):
        amount = _D(result.get(key, 0))
        if amount > 0:
            steps.append(
                {
                    'label': label,
                    'amount': amount,
                    'is_deduction': True,
                    'note': 'Included in this reviewed payroll',
                    'icon': '',
                }
            )

    steps.append(
        {
            'label': 'Net Pay',
            'amount': net,
            'note': 'What the employee takes home',
            'is_deduction': False,
            'icon': '✅',
            'is_final': True,
        }
    )

    # Effective tax rate
    effective_rate = (tax / gross * 100).quantize(Q, rounding=ROUND_HALF_UP) if gross > 0 else Decimal('0')

    # Plain-language summary
    summary = (
        f'ETB {gross:,.2f} gross → Pension {pension:,.2f} → Taxable {taxable:,.2f} → Tax {tax:,.2f} → Net {net:,.2f}'
    )
    if pension_savings > 0:
        summary += f' (Pension saves ETB {pension_savings:,.2f}/month in tax — legacy rule, not current law)'

    return {
        'steps': steps,
        'effective_tax_rate': effective_rate,
        'pension_savings': pension_savings,
        'summary': summary,
    }
