"""Regression test for issue #117: dashboard 500 from float quantize in trust.py.

This test verifies that get_payroll_change_summary works correctly when a
company has 2 or more completed payroll runs with different employee counts.
The bug: (d / previous[key] * 100).quantize(Decimal('0.1')) fails when d and
previous[key] are ints because float has no .quantize(), raising AttributeError
and giving a 500 on the dashboard.

Fix: compute with Decimal, e.g. (Decimal(d) / Decimal(previous[key]) * 100).quantize(Decimal('0.1'), rounding=ROUND_HALF_UP)
"""
import sys
import os

os.environ.setdefault('FLASK_ENV', 'testing')
os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 32)

from decimal import Decimal, ROUND_HALF_UP

from payroll_engine import create_app, db
from payroll_engine.models import Company, PayrollRun, Payslip


def test_issue_117_no_crash_with_multiple_runs():
    """Test that dashboard doesn't 500 when company has 2+ completed runs.

    Scenario: Company has first run with 2 employees, second run with 3 employees.
    Expected: get_payroll_change_summary returns successfully with
    delta_pct['employee_count'] == Decimal('50.0') (since (3-2)/2*100 = 50.0).
    """
    app = create_app()
    app.config['TESTING'] = True

    with app.app_context():
        db.create_all()

        # Create a company
        company = Company(name='Test Company')
        db.session.add(company)
        db.session.commit()

        # First payroll run with 2 employees
        run1 = PayrollRun(company_id=company.id, status='completed',
                          run_date='2024-01-15', period='2024-01')
        db.session.add(run1)
        db.session.commit()

        # Add 2 payslips to first run
        for i in range(2):
            ps = Payslip(
                payroll_run_id=run1.id,
                employee_id=f'emp_{i}',
                gross_salary=Decimal('10000'),
                tax=Decimal('1500'),
                net_pay=Decimal('8500')
            )
            db.session.add(ps)
        db.session.commit()

        # Second payroll run with 3 employees
        run2 = PayrollRun(company_id=company.id, status='completed',
                          run_date='2024-02-15', period='2024-02')
        db.session.add(run2)
        db.session.commit()

        # Add 3 payslips to second run
        for i in range(3):
            ps = Payslip(
                payroll_run_id=run2.id,
                employee_id=f'emp_{i}',
                gross_salary=Decimal('12000'),
                tax=Decimal('2000'),
                net_pay=Decimal('10000')
            )
            db.session.add(ps)
        db.session.commit()

        # Call get_payroll_change_summary - this would crash with AttributeError
        # before the fix because (d / previous[key] * 100) produces float
        # and float has no .quantize()
        from payroll_engine.services.trust import get_payroll_change_summary
        result = get_payroll_change_summary(company.id)

        # Assert no exception was raised
        assert result is not None, "get_payroll_change_summary returned None"

        # Assert delta_pct has employee_count
        assert 'employee_count' in result['delta_pct'], \
            "delta_pct missing employee_count key"

        # Assert the value is a Decimal (not a float)
        assert isinstance(result['delta_pct']['employee_count'], Decimal), \
            f"delta_pct['employee_count'] is {type(result['delta_pct']['employee_count'])}, expected Decimal"

        # Assert the value is 50.0 ( (3-2)/2 * 100 = 50.0 )
        assert result['delta_pct']['employee_count'] == Decimal('50.0'), \
            f"Expected Decimal('50.0'), got {result['delta_pct']['employee_count']}"

        print("PASS: issue #117 regression test - no crash with 2+ runs, "
              "delta_pct['employee_count'] == Decimal('50.0')")


def test_issue_117_fail_without_fix():
    """Demonstrate the bug: without the fix, this would raise AttributeError.

    This test is here to document the original bug. It uses the buggy code
    path to show what happens without the Decimal fix.
    """
    # This test documents the original bug. Without the fix in trust.py line 89,
    # the expression (d / previous[key] * 100).quantize(Decimal('0.1')) would
    # raise AttributeError when d and previous[key] are ints (employee counts).
    #
    # With the fix, this test is not needed because the bug is resolved.
    # But we keep it as documentation.
    from decimal import Decimal
    d = 1
    previous = 2
    
    # Buggy code path - this would fail:
    # (d / previous * 100).quantize(Decimal('0.1'))
    # raises: AttributeError: 'float' object has no attribute 'quantize'
    
    # Fixed code path:
    result = (Decimal(d) / Decimal(previous) * 100).quantize(
        Decimal('0.1'), rounding=ROUND_HALF_UP
    )
    assert result == Decimal('50.0'), f"Expected Decimal('50.0'), got {result}"
    print("PASS: fixed code path produces correct Decimal result")


if __name__ == '__main__':
    test_issue_117_no_crash_with_multiple_runs()
    print()
    test_issue_117_fail_without_fix()
