"""Focused tests for Coding Pass 3 — Front-Door Readiness & Bank Input Safety."""

import os
import sys
from decimal import Decimal

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from payroll_engine import create_app, db
from payroll_engine.models import Company, Employee, TenantQuery
from payroll_engine.services.employee_service import parse_employee_form
from payroll_engine.services.readiness import (
    format_bank_account,
    get_bank_provider_choices,
    get_employee_plan_status,
    get_incomplete_employees,
    get_readiness_counts,
    group_review_issues,
    is_valid_bank_format,
    parse_stored_bank,
    validate_bank_input,
)


@pytest.fixture
def app():
    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        TenantQuery.register_model(Company)
        TenantQuery.register_model(Employee)
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


@pytest.fixture
def owner_and_company(app):
    """Create a company and owner user."""
    from payroll_engine.models import User

    with app.app_context():
        company = Company(name='Test PLC')
        db.session.add(company)
        db.session.flush()
        user = User(phone='0911000000', company_id=company.id, role='owner')
        user.set_password('Test1234!')
        db.session.add(user)
        db.session.commit()
        return user.id, company.id


def _login(client):
    """Helper to log in as owner."""
    client.post(
        '/auth/login',
        data={
            'login_id': '0911000000',
            'password': 'Test1234!',
        },
        follow_redirects=True,
    )


class TestBankProviderChoices:
    """Test bank provider dropdown choices."""

    def test_choices_include_required_providers(self):
        choices = get_bank_provider_choices()
        keys = [c['key'] for c in choices]
        required = ['cbe', 'telebirr', 'awash', 'dashen', 'boa', 'wegagen', 'nib']
        for r in required:
            assert r in keys, f'Missing required provider: {r}'

    def test_telebirr_flagged_as_mobile(self):
        choices = get_bank_provider_choices()
        telebirr = next(c for c in choices if c['key'] == 'telebirr')
        assert telebirr['is_telebirr'] is True
        mpesa = next(c for c in choices if c['key'] == 'mpesa')
        assert mpesa['is_telebirr'] is True

    def test_cbe_not_flagged_as_mobile(self):
        choices = get_bank_provider_choices()
        cbe = next(c for c in choices if c['key'] == 'cbe')
        assert cbe['is_telebirr'] is False


class TestBankAccountFormatting:
    """Test formatting of bank account for storage."""

    def test_cbe_formatting(self):
        result = format_bank_account('cbe', '1000123456789')
        assert result == 'cbe:1000123456789'

    def test_dashen_formatting(self):
        result = format_bank_account('dashen', '0990123456789')
        assert result == 'dashen:0990123456789'

    def test_telebirr_formatting_strips_leading_zero(self):
        result = format_bank_account('telebirr', '0912345678')
        assert result == 'telebirr:912345678'

    def test_telebirr_formatting_without_leading_zero(self):
        result = format_bank_account('telebirr', '912345678')
        assert result == 'telebirr:912345678'

    def test_mpesa_formatting(self):
        result = format_bank_account('mpesa', '0712345678')
        assert result == 'mpesa:712345678'

    def test_empty_provider_returns_empty(self):
        result = format_bank_account('', '123456')
        assert result == ''

    def test_empty_account_returns_empty(self):
        result = format_bank_account('cbe', '')
        assert result == ''


class TestBankAccountParsing:
    """Test parsing of stored bank values."""

    def test_parse_prefixed_cbe(self):
        provider, account = parse_stored_bank('cbe:1000123456789')
        assert provider == 'cbe'
        assert account == '1000123456789'

    def test_parse_prefixed_telebirr(self):
        provider, account = parse_stored_bank('telebirr:912345678')
        assert provider == 'telebirr'
        assert account == '912345678'

    def test_parse_bare_13_digit_bank(self):
        provider, account = parse_stored_bank('1000123456789')
        assert provider is None
        assert account == '1000123456789'

    def test_parse_bare_telebirr_phone(self):
        provider, account = parse_stored_bank('0912345678')
        assert provider == 'telebirr'
        assert account == '912345678'

    def test_parse_empty_returns_none(self):
        provider, account = parse_stored_bank('')
        assert provider is None
        assert account is None
        provider, account = parse_stored_bank(None)
        assert provider is None
        assert account is None


class TestBankInputValidation:
    """Test validation of bank input at entry/edit time."""

    def test_valid_cbe_account(self):
        is_valid, error = validate_bank_input('cbe', '1000123456789')
        assert is_valid is True
        assert error is None

    def test_invalid_cbe_too_short(self):
        is_valid, error = validate_bank_input('cbe', '100012345')
        assert is_valid is False
        assert '13' in error

    def test_valid_telebirr_phone(self):
        is_valid, error = validate_bank_input('telebirr', '912345678')
        assert is_valid is True
        assert error is None

    def test_telebirr_with_leading_zero_accepted(self):
        is_valid, error = validate_bank_input('telebirr', '0912345678')
        assert is_valid is True
        assert error is None

    def test_invalid_telebirr_wrong_prefix(self):
        is_valid, error = validate_bank_input('telebirr', '812345678')
        assert is_valid is False
        assert '9 or 7' in error

    def test_invalid_telebirr_too_short(self):
        is_valid, _error = validate_bank_input('telebirr', '91234567')
        assert is_valid is False

    def test_valid_mpesa(self):
        is_valid, error = validate_bank_input('mpesa', '712345678')
        assert is_valid is True
        assert error is None

    def test_missing_provider(self):
        is_valid, error = validate_bank_input('', '123456')
        assert is_valid is False
        assert 'select a bank' in error.lower()

    def test_missing_account(self):
        is_valid, error = validate_bank_input('cbe', '')
        assert is_valid is False
        assert 'required' in error.lower()

    def test_unknown_provider_rejected(self):
        is_valid, error = validate_bank_input('unknown_bank', '123456')
        assert is_valid is False
        assert 'unknown provider' in error.lower()


class TestBankFormatValidation:
    """Test validation of stored bank format."""

    def test_valid_cbe_format(self):
        assert is_valid_bank_format('cbe:1000123456789') is True

    def test_valid_telebirr_format(self):
        assert is_valid_bank_format('telebirr:912345678') is True

    def test_invalid_cbe_format_wrong_digits(self):
        assert is_valid_bank_format('cbe:100012345') is False

    def test_missing_bank_false(self):
        assert is_valid_bank_format('') is False
        assert is_valid_bank_format(None) is False

    def test_legacy_bare_13_digits_unknown_bank(self):
        # Bare 13-digit without provider prefix - unknown bank but has format
        assert is_valid_bank_format('1000123456789') is False  # no channel prefix

    def test_synthetic_placeholder_false(self):
        assert is_valid_bank_format('SYNTHETIC-BANK-01') is False


class TestEmployeeFormParsing:
    """Test parsing of employee form with new bank fields."""

    def test_parse_structured_bank_fields(self):
        form_data = {
            'employee_id': 'EMP001',
            'first_name': 'Abebe',
            'father_name': 'Kebede',
            'grandfather_name': '',
            'phone': '0911223344',
            'basic_salary': '10000',
            'allowances': '0',
            'bank_provider': 'cbe',
            'bank_account_number': '1000123456789',
            'tin': '1234567890',
            'salary_reason': 'new_hire',
        }
        data, error = parse_employee_form(form_data)
        assert error is None
        assert data['bank_account'] == 'cbe:1000123456789'

    def test_parse_structured_telebirr(self):
        form_data = {
            'employee_id': 'EMP001',
            'first_name': 'Abebe',
            'father_name': 'Kebede',
            'grandfather_name': '',
            'phone': '0911223344',
            'basic_salary': '10000',
            'allowances': '0',
            'bank_provider': 'telebirr',
            'bank_account_number': '0912345678',
            'salary_reason': 'new_hire',
        }
        data, error = parse_employee_form(form_data)
        assert error is None
        assert data['bank_account'] == 'telebirr:912345678'

    def test_parse_legacy_bank_account(self):
        form_data = {
            'employee_id': 'EMP001',
            'first_name': 'Abebe',
            'father_name': 'Kebede',
            'grandfather_name': '',
            'phone': '0911223344',
            'basic_salary': '10000',
            'allowances': '0',
            'bank_account': 'cbe:1000123456789',
            'salary_reason': 'new_hire',
        }
        data, error = parse_employee_form(form_data)
        assert error is None
        assert data['bank_account'] == 'cbe:1000123456789'

    def test_parse_rejects_invalid_cbe(self):
        form_data = {
            'employee_id': 'EMP001',
            'first_name': 'Abebe',
            'father_name': 'Kebede',
            'grandfather_name': '',
            'phone': '0911223344',
            'basic_salary': '10000',
            'allowances': '0',
            'bank_provider': 'cbe',
            'bank_account_number': '123',  # too short
            'salary_reason': 'new_hire',
        }
        _data, error = parse_employee_form(form_data)
        assert error is not None
        assert '13' in error

    def test_parse_rejects_missing_provider(self):
        form_data = {
            'employee_id': 'EMP001',
            'first_name': 'Abebe',
            'father_name': 'Kebede',
            'grandfather_name': '',
            'phone': '0911223344',
            'basic_salary': '10000',
            'allowances': '0',
            'bank_account_number': '1000123456789',  # provider missing
            'salary_reason': 'new_hire',
        }
        _data, error = parse_employee_form(form_data)
        assert error is not None
        assert 'select a bank' in error.lower()

    def test_parse_rejects_missing_account(self):
        form_data = {
            'employee_id': 'EMP001',
            'first_name': 'Abebe',
            'father_name': 'Kebede',
            'grandfather_name': '',
            'phone': '0911223344',
            'basic_salary': '10000',
            'allowances': '0',
            'bank_provider': 'cbe',  # account missing
            'salary_reason': 'new_hire',
        }
        _data, error = parse_employee_form(form_data)
        assert error is not None
        assert 'required' in error.lower()


class TestReadinessCounts:
    """Test readiness counts for Dashboard and Prepare Payroll."""

    def test_get_readiness_counts(self, app, client, owner_and_company):
        from payroll_engine.models import Employee

        _uid, cid = owner_and_company

        with app.app_context():
            # Create employees with various states
            emp1 = Employee(
                employee_id='EMP001',
                name='Complete Employee',
                phone='0911000001',
                basic_salary=Decimal('10000'),
                allowances=Decimal('0'),
                company_id=cid,
                bank_account='cbe:1000123456789',
                tin='1234567890',
            )
            emp2 = Employee(
                employee_id='EMP002',
                name='Missing TIN',
                phone='0911000002',
                basic_salary=Decimal('10000'),
                allowances=Decimal('0'),
                company_id=cid,
                bank_account='cbe:1000123456789',
                tin='',
            )
            emp3 = Employee(
                employee_id='EMP003',
                name='Missing Bank',
                phone='0911000003',
                basic_salary=Decimal('10000'),
                allowances=Decimal('0'),
                company_id=cid,
                bank_account='',
                tin='1234567891',
            )
            emp4 = Employee(
                employee_id='EMP004',
                name='Invalid Bank',
                phone='0911000004',
                basic_salary=Decimal('10000'),
                allowances=Decimal('0'),
                company_id=cid,
                bank_account='cbe:123',  # invalid format
                tin='1234567892',
            )
            emp5 = Employee(
                employee_id='EMP005',
                name='Legacy Bank Only',
                phone='0911000005',
                basic_salary=Decimal('10000'),
                allowances=Decimal('0'),
                company_id=cid,
                bank_or_telebirr='telebirr:912345678',
                tin='1234567893',
            )
            db.session.add_all([emp1, emp2, emp3, emp4, emp5])
            db.session.commit()

            readiness = get_readiness_counts(cid)

            assert readiness['total_employees'] == 5
            assert readiness['missing_tin'] == 1  # emp2
            assert readiness['missing_bank'] == 1  # emp3
            assert readiness['invalid_bank_format'] == 1  # emp4
            # emp5 has valid legacy bank_or_telebirr - should not count as missing/invalid

    def test_get_employee_plan_status(self, app, client, owner_and_company):
        from payroll_engine.models import Company

        _uid, cid = owner_and_company

        with app.app_context():
            company = db.session.get(Company, cid)
            status = get_employee_plan_status(company)
            assert 'plan_name' in status
            assert 'used' in status
            assert 'max' in status
            assert 'allowed' in status


class TestIncompleteEmployees:
    """Test getting incomplete employees for Bulk Fix page."""

    def test_get_incomplete_employees(self, app, client, owner_and_company):
        from payroll_engine.models import Employee

        _uid, cid = owner_and_company

        with app.app_context():
            emp1 = Employee(
                employee_id='EMP001',
                name='Complete Employee',
                phone='0911000001',
                basic_salary=Decimal('10000'),
                allowances=Decimal('0'),
                company_id=cid,
                bank_account='cbe:1000123456789',
                tin='1234567890',
            )
            emp2 = Employee(
                employee_id='EMP002',
                name='Missing TIN',
                phone='0911000002',
                basic_salary=Decimal('10000'),
                allowances=Decimal('0'),
                company_id=cid,
                bank_account='cbe:1000123456789',
                tin='',
            )
            emp3 = Employee(
                employee_id='EMP003',
                name='Missing Bank',
                phone='0911000003',
                basic_salary=Decimal('10000'),
                allowances=Decimal('0'),
                company_id=cid,
                bank_account='',
                tin='1234567891',
            )
            db.session.add_all([emp1, emp2, emp3])
            db.session.commit()

            incomplete = get_incomplete_employees(cid)
            assert len(incomplete) == 2
            names = [e.name for e in incomplete]
            assert 'Missing TIN' in names
            assert 'Missing Bank' in names
            assert 'Complete Employee' not in names


class TestGroupedReviewIssues:
    """Test grouping of repeated review issues."""

    def test_group_sorted_issues(self):
        # Create mock issues
        class MockIssue:
            def __init__(self, code, title, employee_id, employee_name, blocking=False, severity='medium'):
                self.code = code
                self.title = title
                self.employee_id = employee_id
                self.employee_name = employee_name
                self.blocking = blocking
                self.severity = severity
                self.description = title
                self.impact = title
                self.cause = ''
                self.recommendation = ''
                self.action_required = ''
                self.action_url = None

        issues = [
            MockIssue('MISSING_TIN', 'Missing TIN', 'EMP001', 'Abebe', blocking=True),
            MockIssue('MISSING_TIN', 'Missing TIN', 'EMP002', 'Kebede', blocking=True),
            MockIssue('MISSING_BANK', 'Missing Bank', 'EMP003', 'Alemu', blocking=False),
            MockIssue('FIRST_PAYROLL', 'First Payroll', 'EMP004', 'Tigist', blocking=False),
        ]

        class MockFinding:
            def __init__(self, rule_code, message, employee_id, employee_name, severity='BLOCK', overridden=False):
                self.rule_code = rule_code
                self.message = message
                self.employee_id = employee_id
                self.employee_name = employee_name
                self.severity = severity
                self.overridden = overridden
                self.hint = ''

        findings = [
            MockFinding('MISSING_BANK', 'Missing Bank', 'EMP005', 'Hana', severity='BLOCK'),
            MockFinding('MISSING_TIN', 'Missing TIN', 'EMP006', 'Dawit', severity='BLOCK'),
        ]

        grouped = group_review_issues(issues, findings)

        # Should have 3 groups: MISSING_TIN:blocking, MISSING_BANK_ACCOUNT:blocking, FIRST_PAYROLL:review
        assert len(grouped) == 3

        # MISSING_TIN should have 3 employees (2 from issues + 1 from findings), blocking level
        missing_tin_group = grouped.get('MISSING_TIN:blocking')
        assert missing_tin_group is not None
        assert missing_tin_group['count'] == 3
        assert len(missing_tin_group['employees']) == 3
        assert missing_tin_group['issue'].blocking is True
        assert missing_tin_group['issue'].code == 'MISSING_TIN'

        # MISSING_BANK_ACCOUNT should have 2 employees (1 from issues + 1 from findings), blocking level (merged from MISSING_BANK)
        missing_bank_group = grouped.get('MISSING_BANK_ACCOUNT:blocking')
        assert missing_bank_group is not None
        assert missing_bank_group['count'] == 2
        assert missing_bank_group['issue'].code == 'MISSING_BANK_ACCOUNT'

        # FIRST_PAYROLL should have 1 employee, review level
        first_payroll_group = grouped.get('FIRST_PAYROLL:review')
        assert first_payroll_group is not None
        assert first_payroll_group['count'] == 1
        assert first_payroll_group['issue'].blocking is False


class TestBulkFixIntegration:
    """Integration tests for Bulk Fix page (require full app context)."""

    def test_bulk_fix_page_loads(self, app, client, owner_and_company):
        _uid, cid = owner_and_company
        _login(client)

        with app.app_context():
            from payroll_engine.models import Employee

            emp = Employee(
                employee_id='EMP001',
                name='Test Employee',
                phone='0911000001',
                basic_salary=Decimal('10000'),
                allowances=Decimal('0'),
                company_id=cid,
                bank_account='',
                tin='',
            )
            db.session.add(emp)
            db.session.commit()

        resp = client.get('/employees/bulk-fix-missing')
        assert resp.status_code == 200
        assert b'Bulk Fix Missing Details' in resp.data
        assert b'Test Employee' in resp.data

    def test_bulk_fix_updates_tin_and_bank(self, app, client, owner_and_company):
        from payroll_engine.models import Employee

        _uid, cid = owner_and_company
        _login(client)

        with app.app_context():
            emp = Employee(
                employee_id='EMP001',
                name='Test Employee',
                phone='0911000001',
                basic_salary=Decimal('10000'),
                allowances=Decimal('0'),
                company_id=cid,
                bank_account='',
                tin='',
            )
            db.session.add(emp)
            db.session.commit()
            emp_id = emp.id

        # Submit bulk fix
        resp = client.post(
            '/employees/bulk-fix-missing',
            data={
                'emp_id': [str(emp_id)],
                f'tin_{emp_id}': '1234567890',
                f'bank_provider_{emp_id}': 'cbe',
                f'bank_account_number_{emp_id}': '1000123456789',
            },
            follow_redirects=True,
        )

        assert resp.status_code == 200
        with app.app_context():
            emp = db.session.get(Employee, emp_id)
            assert emp.tin == '1234567890'
            assert emp.bank_account == 'cbe:1000123456789'
