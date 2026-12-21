"""Independent pilot-launch golden financial cases.

Every expected amount below is a literal worked by hand from the recorded
policy (2025 monthly PAYE schedule, 7%/11% pension on basic, overtime
multipliers on basic/208, transport exemption = lower of ETB 2,200 or 25% of
basic, worksheet absence as a post-tax reduction, rounding once per money
step with ROUND_HALF_UP). No expected value is produced by the application
code. These examples validate the engine against the documented rules; they
are not legal certification.
"""

from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.usefixtures('synthetic_calculation_rule')

FOR_DATE = date(2026, 11, 1)


def D(value):
    return Decimal(str(value))


# ---------------------------------------------------------------------------
# Literal golden tables (derived independently, see module docstring)
# ---------------------------------------------------------------------------

PAYE_CASES = [
    ('0', '0.00'),
    ('1000', '0.00'),
    ('2000', '0.00'),
    ('2000.01', '0.00'),
    ('2500', '75.00'),
    ('3999.99', '300.00'),
    ('4000', '300.00'),
    ('4000.01', '300.00'),
    ('6999.99', '900.00'),
    ('7000', '900.00'),
    ('7000.01', '900.00'),
    ('9999.99', '1650.00'),
    ('10000', '1650.00'),
    ('10000.01', '1650.00'),
    ('13999.99', '2850.00'),
    ('14000', '2850.00'),
    ('14000.01', '2850.00'),
    ('25000.50', '6700.18'),
    ('100000', '32950.00'),
    ('1234567.89', '430048.76'),
]

PENSION_CASES = [
    ('0', '0.00', '0.00'),
    ('0.01', '0.00', '0.00'),
    ('1', '0.07', '0.11'),
    ('999.99', '70.00', '110.00'),
    ('1800', '126.00', '198.00'),
    ('2500.50', '175.04', '275.06'),
    ('10000', '700.00', '1100.00'),
    ('25000.50', '1750.04', '2750.06'),
    ('100000', '7000.00', '11000.00'),
    ('1234567.89', '86419.75', '135802.47'),
]

OVERTIME_CASES = [
    ('10000', 'day', '1', '72.12'),
    ('10000', 'day', '4', '288.46'),
    ('10000', 'night', '3.5', '294.47'),
    ('10000', 'holiday', '2', '192.31'),
    ('10000', 'rest_day_holiday', '1.5', '180.29'),
    ('20800', 'day', '1', '150.00'),
    ('20800', 'day', '4', '600.00'),
    ('20800', 'night', '3.5', '612.50'),
    ('20800', 'holiday', '2', '400.00'),
    ('20800', 'rest_day_holiday', '1.5', '375.00'),
    ('5200', 'day', '1', '37.50'),
    ('5200', 'day', '4', '150.00'),
    ('5200', 'night', '3.5', '153.13'),
    ('5200', 'holiday', '2', '100.00'),
    ('5200', 'rest_day_holiday', '1.5', '93.75'),
    ('8333.33', 'day', '1', '60.10'),
    ('8333.33', 'day', '4', '240.38'),
    ('8333.33', 'night', '3.5', '245.39'),
    ('8333.33', 'holiday', '2', '160.26'),
    ('8333.33', 'rest_day_holiday', '1.5', '150.24'),
]

# (basic, total allowances, exempt part, sick reduction, overtime, expected)
# expected = (gross, taxable, tax, employee pension, employer pension, net)
LEGACY_CASES = [
    (('1800', '100', '0', '0', ()), ('1900', '1900', '0.00', '126.00', '198.00', '1774.00')),
    (('3000', '200', '0', '0', ()), ('3200', '3200', '180.00', '210.00', '330.00', '2810.00')),
    (('5000', '500', '0', '0', ()), ('5500', '5500', '600.00', '350.00', '550.00', '4550.00')),
    (('8000', '1000', '0', '0', ()), ('9000', '9000', '1400.00', '560.00', '880.00', '7040.00')),
    (('10000', '2000', '0', '0', ()), ('12000', '12000', '2250.00', '700.00', '1100.00', '9050.00')),
    (('12000', '1000', '0', '866.67', ()), ('13000', '13000', '2550.00', '840.00', '1320.00', '8743.33')),
    (('14000', '0', '0', '0', ()), ('14000', '14000', '2850.00', '980.00', '1540.00', '10170.00')),
    (('16000', '2000', '0', '0', ()), ('18000', '18000', '4250.00', '1120.00', '1760.00', '12630.00')),
    (('20800', '1000', '0', '0', (('day', '4'),)), ('22400.00', '22400.00', '5790.00', '1456.00', '2288.00', '15154.00')),
    (('25000.50', '1500.25', '0', '0', ()), ('26500.75', '26500.75', '7225.26', '1750.04', '2750.06', '17525.45')),
    (('10000', '3000', '2200', '0', ()), ('13000', '10800', '1890.00', '700.00', '1100.00', '10410.00')),
    (('8000', '500', '500', '0', ()), ('8500', '8000', '1150.00', '560.00', '880.00', '6790.00')),
    (('4000', '3000', '1000', '0', ()), ('7000', '6000', '700.00', '280.00', '440.00', '6020.00')),
    (('10000', '1000', '0', '500', (('night', '4'),)), ('11336.54', '11336.54', '2050.96', '700.00', '1100.00', '8085.58')),
    (('50000', '10000', '0', '0', ()), ('60000', '60000', '18950.00', '3500.00', '5500.00', '37550.00')),
    (('100000', '3000', '2200', '0', (('rest_day_holiday', '2'),)), ('105403.85', '103203.85', '34071.35', '7000.00', '11000.00', '64332.50')),
]

# (basic, transport, hardship, housing, medical, food, overtime, sick reduction)
# expected = (gross, taxable, tax, employee pension, employer pension, exempt, net, employer cost)
ELEMENTS_CASES = [
    (('10000', '5000', '700', '1500', '0', '0', (), '0'), ('17200', '14300', '2955.00', '700.00', '1100.00', '2900.00', '13545.00', '18300.00')),
    (('8800', '2200', '0', '400', '300', '0', (), '0'), ('11700', '9500', '1525.00', '616.00', '968.00', '2200.00', '9559.00', '12668.00')),
    (('5000', '1000', '300', '0', '0', '0', (('day', '4'),), '0'), ('6444.23', '5144.23', '528.85', '350.00', '550.00', '1300.00', '5565.38', '6994.23')),
    (('4000', '1500', '0', '0', '0', '200', (), '0'), ('5700', '4700.00', '440.00', '280.00', '440.00', '1000.00', '4980.00', '6140.00')),
    (('12000', '3000', '0', '1000', '400', '250', (), '0'), ('16650', '14450', '3007.50', '840.00', '1320.00', '2200.00', '12802.50', '17970.00')),
    (('3000', '750', '0', '0', '0', '0', (('night', '2'),), '100'), ('3800.48', '3050.48', '157.57', '210.00', '330.00', '750.00', '3332.91', '4130.48')),
    (('2000', '600', '500', '0', '0', '0', (), '0'), ('3100', '2100', '15.00', '140.00', '220.00', '1000.00', '2945.00', '3320.00')),
    (('15000', '0', '0', '2000', '500', '0', (), '0'), ('17500', '17500', '4075.00', '1050.00', '1650.00', '0.00', '12375.00', '19150.00')),
]


# ---------------------------------------------------------------------------
# Pure statutory calculators
# ---------------------------------------------------------------------------


@pytest.mark.parametrize('taxable,expected', PAYE_CASES)
def test_paye_schedule_golden_and_breakdown_agree(taxable, expected):
    from payroll_engine.tax import calculate_tax, calculate_tax_breakdown

    result = calculate_tax(D(taxable), FOR_DATE)
    assert result == D(expected)
    breakdown = calculate_tax_breakdown(D(taxable), FOR_DATE)
    assert breakdown['total_tax'] == D(expected)
    assert sum((b['bracket_tax'] for b in breakdown['brackets']), Decimal('0')) == D(expected)


@pytest.mark.parametrize('basic,employee,employer', PENSION_CASES)
def test_pension_golden(basic, employee, employer):
    from payroll_engine.pension import employee_pension, employer_pension, total_pension

    assert employee_pension(D(basic), FOR_DATE) == D(employee)
    assert employer_pension(D(basic), FOR_DATE) == D(employer)
    assert total_pension(D(basic), FOR_DATE) == D(employee) + D(employer)


@pytest.mark.parametrize('basic,kind,hours,expected', OVERTIME_CASES)
def test_overtime_golden(basic, kind, hours, expected):
    from payroll_engine.overtime import calculate_overtime_pay

    assert calculate_overtime_pay(D(basic), D(hours), kind, FOR_DATE) == D(expected)


def test_overtime_limits_warn_without_truncating_pay():
    from payroll_engine.overtime import calculate_total_overtime

    result = calculate_total_overtime(
        D('20800'),
        [
            {'hours': D('1'), 'type': 'day'},
            {'hours': D('12'), 'type': 'night'},  # over 4h/day and weekly total 13h > 12h
        ],
        for_date=FOR_DATE,
    )
    assert result['total_hours'] == D('13')
    # 20800/208 = 100/h; day 1h*1.5 = 150, night 12h*1.75 = 2100
    assert result['total_pay'] == D('2250.00')
    assert result['exceeds_daily_limit'] is True
    assert result['exceeds_weekly_limit'] is True
    assert result['exceeds_monthly_limit'] is False
    assert len(result['warnings']) == 2


# ---------------------------------------------------------------------------
# Complete payroll through the legacy single entry point
# ---------------------------------------------------------------------------


class AllowanceStub:
    """Minimal allowance record shape consumed by calculate_payroll."""

    def __init__(self, amount, exempt):
        amount, exempt = D(amount), D(exempt)
        self.is_active = True
        self.allowance_type = 'transport' if exempt else 'general_allowance'
        self.type_label = 'Transport' if exempt else 'General allowance'
        self.tax_treatment = 'partial' if exempt else 'taxable'
        self.amount = amount
        self.calculated_exempt_amount = exempt
        self.taxable_amount = amount - exempt


@pytest.mark.parametrize('inputs,expected', LEGACY_CASES)
def test_complete_legacy_payroll_golden(inputs, expected):
    from payroll_engine.payroll import calculate_payroll

    basic, allowances, exempt, sick, entries = inputs
    entries = [{'hours': D(hours), 'type': kind} for kind, hours in entries]
    kwargs = {
        'basic_salary': D(basic),
        'allowances': Decimal('0') if D(exempt) else D(allowances),
        'overtime_entries': entries or None,
        'for_date': FOR_DATE,
        'sick_leave_reduction': D(sick),
    }
    if D(exempt):
        kwargs['allowance_records'] = [AllowanceStub(allowances, exempt)]
    result = calculate_payroll(**kwargs)
    fields = ('gross', 'taxable', 'tax', 'pension_employee', 'pension_employer', 'net')
    for field, literal in zip(fields, expected, strict=True):
        assert result[field] == D(literal), f'{field}: {result[field]} != {literal}'
    assert result['net'] == result['gross'] - result['tax'] - result['pension_employee'] - D(sick) - result[
        'total_deductions'
    ]


# ---------------------------------------------------------------------------
# Complete payroll through the catalog elements engine
# ---------------------------------------------------------------------------


@pytest.fixture
def app():
    from payroll_engine import create_app, db
    from payroll_engine.catalog import seed_company_catalog
    from payroll_engine.models import Company

    app = create_app()
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite:///:memory:', WTF_CSRF_ENABLED=False)
    with app.app_context():
        db.create_all()
        from helpers import seed_synthetic_payroll_rule

        seed_synthetic_payroll_rule()
        company = Company(name='Pilot Golden Co')
        db.session.add(company)
        db.session.flush()
        seed_company_catalog(company.id, commit=True)
        app.config['_golden_company_id'] = company.id
        yield app
        db.session.remove()
        db.drop_all()


@pytest.mark.parametrize('inputs,expected', ELEMENTS_CASES)
def test_elements_engine_golden(app, inputs, expected):
    from payroll_engine.impact import _what_if_employee, virtual_assignment
    from payroll_engine.payroll_elements import calculate_payroll_from_assignments

    basic, transport, hardship, housing, medical, food, entries, sick = inputs
    company_id = app.config['_golden_company_id']
    with app.app_context():
        employee = _what_if_employee(D(basic), company_id)
        extras = [virtual_assignment(company_id, 'basic_salary', D(basic), for_date=FOR_DATE)]
        for key, amount in (
            ('transport', transport),
            ('hardship', hardship),
            ('housing', housing),
            ('medical', medical),
            ('food', food),
        ):
            if D(amount) > 0:
                extras.append(virtual_assignment(company_id, key, D(amount), for_date=FOR_DATE))
        overtime = [{'hours': D(h), 'type': kind} for kind, h in entries] or None
        result = calculate_payroll_from_assignments(
            employee,
            company_id,
            FOR_DATE,
            extra_items=extras,
            overtime_entries=overtime,
            sick_leave_reduction=D(sick),
            consume_balances=False,
        )
        fields = (
            'gross',
            'taxable',
            'tax',
            'pension_employee',
            'pension_employer',
            'exempt_allowances',
            'net',
            'employer_cost',
        )
        for field, literal in zip(fields, expected, strict=True):
            assert result[field] == D(literal), f'{field}: {result[field]} != {literal}'
        assert result['net'] == result['gross'] - result['tax'] - result['pension_employee'] - D(sick)
        assert result['total_employer_charges'] == result['pension_employer']


def test_transport_exemption_cap_golden(app):
    """Lower of ETB 2,200 or 25% of basic, rounded to cents by the engine."""
    from payroll_engine.impact import _what_if_employee, virtual_assignment
    from payroll_engine.payroll_elements import calculate_payroll_from_assignments

    company_id = app.config['_golden_company_id']
    cases = [
        ('1000.01', '500', '250.00'),
        ('1000.01', '200', '200.00'),
        ('8000', '3000', '2000.00'),
        ('8800', '2500', '2200.00'),
        ('10000', '2200', '2200.00'),
        ('10000', '2600', '2200.00'),
    ]
    with app.app_context():
        for basic, transport, exempt in cases:
            employee = _what_if_employee(D(basic), company_id)
            extras = [
                virtual_assignment(company_id, 'basic_salary', D(basic), for_date=FOR_DATE),
                virtual_assignment(company_id, 'transport', D(transport), for_date=FOR_DATE),
            ]
            result = calculate_payroll_from_assignments(
                employee, company_id, FOR_DATE, extra_items=extras, consume_balances=False
            )
            assert result['exempt_allowances'] == D(exempt), (basic, transport, result['exempt_allowances'])
            assert result['gross'] == D(basic) + D(transport)
            assert result['taxable'] == result['gross'] - D(exempt)


def test_exempt_cap_helper_golden():
    from payroll_engine.exemption_caps import lower_of_caps, transport_exempt_amount

    assert lower_of_caps(D('5000'), D('2200'), D('25'), D('10000')) == D('2200')
    assert lower_of_caps(D('3000'), D('2200'), D('25'), D('8000')) == D('2000.00')
    assert lower_of_caps(D('500'), D('2200'), D('25'), D('8000')) == D('500')
    assert transport_exempt_amount(D('8800'), D('2500')) == D('2200')
    assert transport_exempt_amount(D('8000'), D('3000')) == D('2000.00')


def test_worksheet_period_start_requires_iso_date():
    """Saving a worksheet requires a valid ISO period_start and selected employees."""
    from werkzeug.datastructures import MultiDict

    from payroll_engine.services.worksheet import parse_changes

    with pytest.raises(ValueError, match='Missing period_start'):
        parse_changes(MultiDict(), company_id=1)
    with pytest.raises(ValueError, match='Invalid period_start'):
        parse_changes(MultiDict({'period_start': 'not-a-date'}), company_id=1)


def test_worksheet_stale_month_rejected():
    """A period_start far in the past (stale month) must be rejected with 400-equivalent ValueError."""
    from datetime import date
    from werkzeug.datastructures import MultiDict

    from payroll_engine.services.worksheet import parse_changes

    with pytest.raises(ValueError, match='too old'):
        parse_changes(MultiDict({'period_start': '2000-01-01'}), company_id=1)

    today = date.today()
    future_month = date(today.year, today.month + 1 if today.month < 12 else 1, 1)
    if today.month == 12:
        future_month = date(today.year + 1, 1, 1)
    with pytest.raises(ValueError, match='future month'):
        parse_changes(MultiDict({'period_start': future_month.isoformat()}), company_id=1)
