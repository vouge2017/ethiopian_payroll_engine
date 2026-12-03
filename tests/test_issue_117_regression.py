"""Regression test for issue #117: dashboard 500 from float quantize in trust.py.

This test verifies that get_payroll_change_summary works correctly when a
company has 2 or more completed payroll runs with different employee counts.
The bug: (d / previous[key] * 100).quantize(Decimal('0.1')) fails when d and
previous[key] are ints because float has no .quantize(), raising AttributeError
and giving a 500 on the dashboard.

Fix: compute with Decimal, e.g. (Decimal(d) / Decimal(previous[key]) * 100).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
"""

import os
from datetime import date

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 32)

from decimal import Decimal

from payroll_engine import create_app, db
from payroll_engine.models import Company, Employee, PayrollRun, Payslip


def test_issue_117_no_crash_with_multiple_runs():
    """Test that dashboard doesn't 500 when company has 2+ completed runs.

    Scenario: Company has first run with 2 employees, second run with 3 employees.
    Expected: get_payroll_change_summary returns successfully with
    delta_pct['employee_count'] == Decimal('50.0') (since (3-2)/2*100 = 50.0),
    delta_pct['employee_count'] is a Decimal, and has_previous is True.
    """
    app = create_app()
    app.config['TESTING'] = True

    with app.app_context():
        db.create_all()

        # Create a company
        company = Company(name='Test Company')
        db.session.add(company)
        db.session.commit()

        # Create employees (required for Payslip foreign keys)
        emp1 = Employee(
            employee_id='EMP001',
            name='Employee One',
            company_id=company.id,
            is_deleted=False,
            basic_salary=Decimal('10000'),
        )
        emp2 = Employee(
            employee_id='EMP002',
            name='Employee Two',
            company_id=company.id,
            is_deleted=False,
            basic_salary=Decimal('12000'),
        )
        emp3 = Employee(
            employee_id='EMP003',
            name='Employee Three',
            company_id=company.id,
            is_deleted=False,
            basic_salary=Decimal('15000'),
        )
        db.session.add_all([emp1, emp2, emp3])
        db.session.commit()

        # First payroll run with 2 employees (emp1, emp2)
        run1 = PayrollRun(company_id=company.id, status='completed', run_date=date(2024, 1, 15), period='2024-01')
        db.session.add(run1)
        db.session.commit()

        # Add 2 payslips to first run (required fields: company_id, employee_pension, employer_pension)
        ps1a = Payslip(
            payroll_run_id=run1.id,
            company_id=company.id,
            employee_id=emp1.id,
            gross_salary=Decimal('10000'),
            tax=Decimal('1500'),
            employee_pension=Decimal('700'),
            employer_pension=Decimal('1100'),
            net_pay=Decimal('8500'),
            payment_status='paid',
        )
        ps1b = Payslip(
            payroll_run_id=run1.id,
            company_id=company.id,
            employee_id=emp2.id,
            gross_salary=Decimal('12000'),
            tax=Decimal('2000'),
            employee_pension=Decimal('840'),
            employer_pension=Decimal('1320'),
            net_pay=Decimal('10000'),
            payment_status='paid',
        )
        db.session.add_all([ps1a, ps1b])
        db.session.commit()

        # Second payroll run with 3 employees (emp1, emp2, emp3)
        run2 = PayrollRun(company_id=company.id, status='completed', run_date=date(2024, 2, 15), period='2024-02')
        db.session.add(run2)
        db.session.commit()

        # Add 3 payslips to second run
        ps2a = Payslip(
            payroll_run_id=run2.id,
            company_id=company.id,
            employee_id=emp1.id,
            gross_salary=Decimal('11000'),
            tax=Decimal('1800'),
            employee_pension=Decimal('770'),
            employer_pension=Decimal('1210'),
            net_pay=Decimal('9200'),
            payment_status='paid',
        )
        ps2b = Payslip(
            payroll_run_id=run2.id,
            company_id=company.id,
            employee_id=emp2.id,
            gross_salary=Decimal('13000'),
            tax=Decimal('2200'),
            employee_pension=Decimal('910'),
            employer_pension=Decimal('1430'),
            net_pay=Decimal('10500'),
            payment_status='paid',
        )
        ps2c = Payslip(
            payroll_run_id=run2.id,
            company_id=company.id,
            employee_id=emp3.id,
            gross_salary=Decimal('15000'),
            tax=Decimal('2500'),
            employee_pension=Decimal('1050'),
            employer_pension=Decimal('1650'),
            net_pay=Decimal('12000'),
            payment_status='paid',
        )
        db.session.add_all([ps2a, ps2b, ps2c])
        db.session.commit()

        # Call get_payroll_change_summary - this would crash with AttributeError
        # before the fix because (d / previous[key] * 100) produces float
        # and float has no .quantize()
        from payroll_engine.services.trust import get_payroll_change_summary

        result = get_payroll_change_summary(company.id)

        # Assert no exception was raised
        assert result is not None, 'get_payroll_change_summary returned None'

        # Assert has_previous is True (we have 2 runs)
        assert result['has_previous'] is True, f'Expected has_previous=True, got {result["has_previous"]}'

        # Assert delta_pct has employee_count
        assert 'employee_count' in result['delta_pct'], 'delta_pct missing employee_count key'

        # Assert the value is a Decimal (not a float)
        assert isinstance(result['delta_pct']['employee_count'], Decimal), (
            f"delta_pct['employee_count'] is {type(result['delta_pct']['employee_count'])}, expected Decimal"
        )

        # Assert the value is 50.0 ( (3-2)/2 * 100 = 50.0 )
        assert result['delta_pct']['employee_count'] == Decimal('50.0'), (
            f"Expected Decimal('50.0'), got {result['delta_pct']['employee_count']}"
        )

        # Assert summary contains expected text
        assert 'employees' in result['summary'].lower(), f'Summary should mention employee count: {result["summary"]}'

        print(
            'PASS: issue #117 regression test - no crash with 2+ runs, '
            "delta_pct['employee_count'] == Decimal('50.0'), has_previous=True"
        )


# Remove test_issue_117_fail_without_fix - it never calls trust.py and proves nothing.
# The fix is verified by the passing test_issue_117_no_crash_with_multiple_runs above.
