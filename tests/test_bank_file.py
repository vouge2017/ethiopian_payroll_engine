"""
Bank file generation tests.

Tests the pre-validation engine, CSV generation, and Excel generation
for Ethiopian bank bulk payment files.
"""

import io
import os
import sys
from decimal import Decimal

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import openpyxl

from payroll_engine.bank_file import (
    MissingPaymentSnapshotError,
    format_amount,
    generate_csv,
    generate_xlsx,
    normalise_payment_account,
    payment_rows_for_payslips,
    validate_account_number,
    validate_payroll_for_bank,
)

# ---------------------------------------------------------------
# Account Validation
# ---------------------------------------------------------------


def test_cbe_valid():
    """13-digit CBE account should pass."""
    valid, err = validate_account_number('1000123456789', 'cbe')
    assert valid is True
    assert err is None


def test_cbe_too_short():
    valid, err = validate_account_number('100012345', 'cbe')
    assert valid is False
    assert '13' in err


def test_cbe_too_long():
    valid, _err = validate_account_number('10001234567890', 'cbe')
    assert valid is False


def test_cbe_letters():
    valid, _err = validate_account_number('1000ABC456789', 'cbe')
    assert valid is False


def test_telebirr_valid():
    """10-digit starting with 09 should pass."""
    valid, _err = validate_account_number('0912345678', 'telebirr')
    assert valid is True


def test_telebirr_07_prefix():
    """10-digit starting with 07 should also pass (Ethio Telecom)."""
    valid, _err = validate_account_number('0712345678', 'telebirr')
    assert valid is True


def test_telebirr_wrong_prefix():
    valid, err = validate_account_number('0512345678', 'telebirr')
    assert valid is False
    assert '09 or 07' in err


def test_empty_account():
    valid, err = validate_account_number('', 'cbe')
    assert valid is False
    assert 'empty' in err.lower()


def test_dashen_valid():
    valid, _err = validate_account_number('1000123456789', 'dashen')
    assert valid is True


def test_awash_valid():
    valid, _err = validate_account_number('1000123456789', 'awash')
    assert valid is True


# ---------------------------------------------------------------
# Payment Account Normalisation
# ---------------------------------------------------------------


def test_prefixed_account_is_kept():
    assert normalise_payment_account('cbe:1000123456789') == 'cbe:1000123456789'
    assert normalise_payment_account(' Dashen:2000111222333 ') == 'dashen:2000111222333'


def test_bare_09_account_is_normalised_to_telebirr():
    assert normalise_payment_account('0912345678') == 'telebirr:0912345678'


@pytest.mark.parametrize(
    'account',
    ['1000123456789', '0712345678', '712345678', '912345678', '2000111222333', '0990123456789'],
)
def test_other_bare_numbers_are_not_guessed(account):
    """Only 09 identifies one channel; 07 is shared with M-Pesa and 13 digits are shared by banks."""
    assert normalise_payment_account(account) == account


class _SnapshotPayslip:
    payslip_type = 'regular'
    net_pay = Decimal('1000.00')
    id = 1

    def __init__(self, bank):
        self.calculation_context = {
            'payment_snapshot': {
                'id': 'E001',
                'name': 'Abebe Kebede',
                'bank': bank,
                'net': '1000.00',
            }
        }


@pytest.mark.parametrize('account', ['1000123456789', '0712345678'])
def test_unescaped_bare_number_blocks_export_with_named_channel_error(monkeypatch, account):
    monkeypatch.setattr('payroll_engine.services.worksheet_review.published_row', lambda payslip: None)

    with pytest.raises(MissingPaymentSnapshotError) as excinfo:
        payment_rows_for_payslips([_SnapshotPayslip(account)])

    message = str(excinfo.value)
    assert 'Abebe Kebede' in message
    assert f'bank account {account!r}' in message
    assert 'expected channel:account' in message


def test_unknown_values_are_kept_unchanged():
    assert normalise_payment_account('not-a-bank-account') == 'not-a-bank-account'
    assert normalise_payment_account('') == ''
    assert normalise_payment_account(None) is None
    assert normalise_payment_account(1234567890123) == 1234567890123


# ---------------------------------------------------------------
# Amount Formatting
# ---------------------------------------------------------------


def test_format_amount_no_commas():
    """Amounts must have no commas."""
    assert ',' not in format_amount(12500.50)


def test_format_amount_two_decimals():
    """Amounts must have exactly 2 decimal places."""
    assert format_amount(12500.5) == '12500.50'
    assert format_amount(12500) == '12500.00'
    assert format_amount(12500.123) == '12500.12'


def test_format_amount_string_type():
    """format_amount returns string, not number."""
    result = format_amount(1000.00)
    assert isinstance(result, str)


# ---------------------------------------------------------------
# Pre-Validation
# ---------------------------------------------------------------


def test_validate_missing_bank():
    """Employee with no bank account should be flagged."""
    employees = [{'id': 'E001', 'name': 'Alice', 'bank': '', 'net': 5000}]
    errors = validate_payroll_for_bank(employees)
    assert len(errors) == 1
    assert 'missing' in errors[0]['error'].lower()


def test_validate_invalid_account():
    """Employee with bad account number should be flagged."""
    employees = [{'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:12345', 'net': 5000}]
    errors = validate_payroll_for_bank(employees)
    assert len(errors) == 1
    assert 'invalid' in errors[0]['error'].lower()


def test_validate_negative_net():
    """Employee with negative net pay should be flagged."""
    employees = [{'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': -100}]
    errors = validate_payroll_for_bank(employees)
    assert len(errors) == 1
    assert 'positive' in errors[0]['error'].lower()


def test_validate_all_valid():
    """Valid employees should produce no errors."""
    employees = [
        {'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 5000},
        {'id': 'E002', 'name': 'Bob', 'bank': 'cbe:1000123456789', 'net': 8000},
    ]
    errors = validate_payroll_for_bank(employees, bank='cbe')
    assert len(errors) == 0


def test_validate_multiple_errors():
    """Multiple employees with issues should all be flagged."""
    employees = [
        {'id': 'E001', 'name': 'Alice', 'bank': '', 'net': 5000},
        {'id': 'E002', 'name': 'Bob', 'bank': 'telebirr:0912345678', 'net': -100},
        {'id': 'E003', 'name': 'Carol', 'bank': 'telebirr:0911111111', 'net': 3000},
    ]
    errors = validate_payroll_for_bank(employees)
    assert len(errors) == 2  # Alice (missing bank) + Bob (negative net)


# ---------------------------------------------------------------
# Duplicate Detection
# ---------------------------------------------------------------


def test_validate_duplicate_employee_id():
    """Same employee appearing twice should be caught."""
    employees = [
        {'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 5000},
        {'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 5000},
    ]
    errors = validate_payroll_for_bank(employees)
    assert any('DUPLICATE' in e['error'] and e.get('severity') == 'BLOCK' for e in errors)


def test_validate_duplicate_bank_account():
    """Two different employees with the same bank account should be caught."""
    employees = [
        {'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 5000},
        {'id': 'E002', 'name': 'Bob', 'bank': 'telebirr:0912345678', 'net': 3000},
    ]
    errors = validate_payroll_for_bank(employees)
    assert any('DUPLICATE ACCOUNT' in e['error'] for e in errors)


def test_validate_different_accounts_ok():
    """Different employees with different accounts should pass."""
    employees = [
        {'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 5000},
        {'id': 'E002', 'name': 'Bob', 'bank': 'telebirr:0987654321', 'net': 3000},
    ]
    errors = validate_payroll_for_bank(employees)
    assert len(errors) == 0


def test_validate_account_change_flagged():
    """Account number changed from previous run should be flagged (not blocked)."""
    employees = [
        {'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0999999999', 'net': 5000},
    ]
    previous = {
        'E001': {'bank': 'telebirr:0912345678', 'net': 5000},
    }
    errors = validate_payroll_for_bank(employees, previous_payslips=previous)
    assert any('ACCOUNT CHANGED' in e['error'] and e.get('severity') == 'FLAG' for e in errors)


def test_validate_account_change_not_flagged_if_same():
    """Same account as previous run should NOT be flagged."""
    employees = [
        {'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 5000},
    ]
    previous = {
        'E001': {'bank': 'telebirr:0912345678', 'net': 5000},
    }
    errors = validate_payroll_for_bank(employees, previous_payslips=previous)
    assert not any('ACCOUNT CHANGED' in e.get('error', '') for e in errors)


def test_validate_new_employee_no_flag():
    """New employee (not in previous run) should not be flagged for account change."""
    employees = [
        {'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 5000},
    ]
    previous = {
        'E002': {'bank': 'telebirr:0987654321', 'net': 3000},  # Different employee
    }
    errors = validate_payroll_for_bank(employees, previous_payslips=previous)
    assert not any('ACCOUNT CHANGED' in e.get('error', '') for e in errors)


# ---------------------------------------------------------------
# CSV Generation
# ---------------------------------------------------------------


def test_csv_has_headers():
    employees = [{'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 5000}]
    csv_bytes = generate_csv(employees, period='July 2025')
    lines = csv_bytes.decode('utf-8').strip().split('\n')
    assert 'account_number' in lines[0]
    assert 'amount' in lines[0]


def test_csv_account_is_text():
    """Account number in CSV must be a plain string, not scientific notation."""
    employees = [{'id': 'E001', 'name': 'Alice', 'bank': 'bank:cbe:1000123456789', 'net': 5000}]
    csv_bytes = generate_csv(employees, bank='cbe', period='July 2025')
    content = csv_bytes.decode('utf-8')
    assert '1000123456789' in content
    assert 'E+' not in content  # No scientific notation
    assert 'e+' not in content


def test_csv_amount_no_commas():
    """Amounts must not have commas."""
    employees = [{'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 12500.50}]
    csv_bytes = generate_csv(employees, period='July 2025')
    content = csv_bytes.decode('utf-8')
    assert '12,500' not in content
    assert '12500.50' in content


def test_csv_uses_net_pay():
    """CSV amount should be net pay, not gross."""
    employees = [{'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 7481.00}]
    csv_bytes = generate_csv(employees, period='July 2025')
    content = csv_bytes.decode('utf-8')
    assert '7481.00' in content


def test_csv_currency_is_etb():
    employees = [{'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 5000}]
    csv_bytes = generate_csv(employees, period='July 2025')
    content = csv_bytes.decode('utf-8')
    assert 'ETB' in content


def test_csv_narrative_includes_id_and_name():
    """Narrative should include employee ID to disambiguate same names."""
    employees = [{'id': 'E001', 'name': 'Abebe Kebede', 'bank': 'telebirr:0912345678', 'net': 5000}]
    csv_bytes = generate_csv(employees, period='July 2025')
    content = csv_bytes.decode('utf-8')
    assert 'E001' in content
    assert 'Abebe Kebede' in content
    assert 'July 2025' in content


def test_csv_same_name_different_ids():
    """Two employees with same name but different IDs should have different narratives."""
    employees = [
        {'id': 'E001', 'name': 'Abebe Kebede', 'bank': 'telebirr:0912345678', 'net': 5000},
        {'id': 'E002', 'name': 'Abebe Kebede', 'bank': 'telebirr:0987654321', 'net': 3000},
    ]
    csv_bytes = generate_csv(employees, period='July 2025')
    lines = csv_bytes.decode('utf-8').strip().split('\n')
    # Both lines should have the name, but with different IDs
    assert 'E001 Abebe Kebede' in lines[1]
    assert 'E002 Abebe Kebede' in lines[2]


def test_csv_multiple_employees():
    employees = [
        {'id': 'E001', 'name': 'Alice', 'bank': 'telebirr:0912345678', 'net': 5000},
        {'id': 'E002', 'name': 'Bob', 'bank': 'telebirr:0987654321', 'net': 8000},
    ]
    csv_bytes = generate_csv(employees, period='July 2025')
    lines = csv_bytes.decode('utf-8').strip().split('\n')
    assert len(lines) == 3  # header + 2 data rows


def test_payment_exports_round_amounts_half_up_and_preserve_workbook_values():
    """CSV and XLSX must contain the same exact, cent-rounded payment amounts."""
    employees = [
        {'id': 'E001', 'name': 'Abebe Kebede', 'bank': 'cbe:1000123456789', 'net': Decimal('12500.125')},
    ]

    csv_rows = generate_csv(employees, bank='cbe', period='October 2026').decode('utf-8').splitlines()
    assert csv_rows[1].split(',') == ['1000123456789', '12500.13', 'October 2026 salary - E001 Abebe Kebede', 'ETB']

    workbook = openpyxl.load_workbook(io.BytesIO(generate_xlsx(employees, bank='cbe', period='October 2026')))
    sheet = workbook.active
    assert sheet['A6'].value == '1000123456789'
    assert sheet['A6'].number_format == '@'
    assert Decimal(str(sheet['B6'].value)) == Decimal('12500.13')
    assert sheet['C6'].value == 'October 2026 salary - E001 Abebe Kebede'
    assert sheet['D6'].value == 'ETB'
    assert Decimal(str(sheet['B7'].value)) == Decimal('12500.13')


@pytest.mark.parametrize('generator', [generate_csv, generate_xlsx])
@pytest.mark.parametrize('amount', [Decimal('-100.00'), Decimal('0.00')])
def test_payment_generators_refuse_nonpositive_amounts(generator, amount):
    employees = [
        {'id': 'E001', 'name': 'Alice Example', 'bank': 'cbe:1000123456789', 'net': amount},
    ]

    with pytest.raises(ValueError, match=rf'Alice Example.*{amount}'):
        generator(employees, bank='cbe', period='October 2026')
