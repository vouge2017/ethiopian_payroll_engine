"""ERCA export gap fixes: bonus-in-transport, TIN/cost sharing/net pay defaults."""

from decimal import Decimal

from payroll_engine.report_templates import ERCA_DEFAULT_COLUMNS


def test_default_columns_include_tin_cost_sharing_net_pay_enabled():
    keys = {c['key']: c for c in ERCA_DEFAULT_COLUMNS}
    assert keys['tin']['enabled'] is True
    assert keys['cost_sharing']['enabled'] is True
    assert keys['net_pay']['enabled'] is True
    # order: tin after employee_name
    by_order = sorted(ERCA_DEFAULT_COLUMNS, key=lambda c: c['order'])
    labels = [c['key'] for c in by_order]
    assert labels.index('tin') == labels.index('employee_name') + 1
    assert labels.index('cost_sharing') == labels.index('tax_withheld') + 1
    assert labels.index('net_pay') == len(labels) - 1


def test_cost_sharing_in_column_library():
    from payroll_engine.report_templates import COLUMN_LIBRARY

    cs = [c for c in COLUMN_LIBRARY if c['key'] == 'cost_sharing'][0]
    assert cs['data_path'] == '_pay_item:cost_sharing'
    assert cs['label'] == 'Cost Sharing'


class _FakePayslip:
    def __init__(self, line_items):
        self.line_items = line_items
        self.company_id = 1
        self.payroll_run_id = None
        self.employee = type('E', (), {'name': 'X', 'tin': '123', 'basic_salary': Decimal('10000')})()

    @property
    def basic(self):
        return Decimal('10000')


def test_bonus_not_in_transport_and_in_other_taxable():
    from payroll_engine.report_templates import get_column_value

    lines = [
        {'item_key': 'basic_salary', 'item_label': 'Basic Salary', 'classification': 'earning', 'earned_amount': '10000'},
        {'item_key': 'transport', 'item_label': 'Transport Allowance', 'classification': 'earning', 'earned_amount': '2200'},
        {'item_key': 'housing', 'item_label': 'Housing', 'classification': 'earning', 'earned_amount': '3000'},
        {'item_key': 'worksheet_bonus', 'item_label': 'Monthly Bonus', 'classification': 'earning', 'earned_amount': '1500'},
        {'item_key': 'overtime', 'item_label': 'Overtime', 'classification': 'earning', 'earned_amount': '500'},
        # legacy bonus mislabelled as transport
        {'item_key': 'transport', 'item_label': 'Bonus', 'classification': 'earning', 'earned_amount': '800'},
    ]
    ps = _FakePayslip(lines)
    transport = get_column_value(ps, '_transport_allowance', snapshot=object())
    assert transport == Decimal('2200.00')