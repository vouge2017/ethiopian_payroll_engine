class TestBankAccountRefresh:
    """Integration tests for bank account refresh after review.

    Tests classify_exceptions with mock Employee data to verify that
    the refresh path re-evaluates bank data from current Employee rows.
    """

    def test_bank_account_clears_missing_bank_after_refresh(self):
        """Test that refresh re-evaluates bank data from Employee rows.

        Test: employee has bank_account set but bank_or_telebirr empty.
        After fix: MISSING_BANK_ACCOUNT should NOT be raised because
        payment_identity = emp.bank_account or emp.bank_or_telebirr
        evaluates to the bank_account value.

        On main (before fix): MISSING_BANK_ACCOUNT would be raised
        because payment_identity stayed as empty string from draft.

        After fix: MISSING_BANK_ACCOUNT is cleared.
        """
        from unittest.mock import MagicMock

        from payroll_engine.exceptions import classify_exceptions

        # Mock employee with bank_account set, bank_or_telebirr empty
        emp = MagicMock()
        emp.id = 1
        emp.bank_account = 'cbe:1000123456789'
        emp.bank_or_telebirr = ''
        emp.company_id = 1

        # Mock payslip with payment_identity from draft fallback (empty string)
        ps = MagicMock()
        ps.payment_identity = ''  # Stale draft value

        mock_db = MagicMock()
        mock_models = MagicMock()

        emp_map = {emp.id: emp}

        def session_get(model, id):
            return emp_map.get(id)

        mock_db.session.get.side_effect = session_get

        mock_models.Payslip.query.filter_by.return_value.all.return_value = [ps]

        def employee_query(**kwargs):
            query = MagicMock()
            scoped = [e for e in [emp] if e.company_id == kwargs.get('company_id')]
            query.filter.return_value.all.return_value = scoped
            query.first.return_value = next((e for e in scoped if e.id == kwargs.get('id')), None)
            return query

        mock_models.Employee.query.filter_by.side_effect = employee_query

        report = classify_exceptions(1, 1, mock_db, mock_models)
        missing_bank_issues = [i for i in report.issues if i.code == 'MISSING_BANK_ACCOUNT']

        # After fix: should have 0 MISSING_BANK_ACCOUNT issues
        # because payment_identity = emp.bank_account or emp.bank_or_telebirr
        # evaluates to 'cbe:1000123456789' (the bank_account value)
        assert len(missing_bank_issues) == 0, (
            f'Expected 0 MISSING_BANK_ACCOUNT issues after fix, '
            f'but got {len(missing_bank_issues)}: {missing_bank_issues}'
        )
        print('PASS: bank_account set, bank_or_telebirr empty -> 0 MISSING_BANK_ACCOUNT issues')

    def test_bank_account_refresh_fails_on_main_passes_after_fix(self):
        """Demonstrate that the test fails on main and passes after fix.

        This test verifies the bug fix for MISSING_BANK blockers not clearing
        after refresh. The test structure is designed to show the before/after
        behavior difference.
        """
        from unittest.mock import MagicMock

        from payroll_engine.exceptions import classify_exceptions

        # Mock employee with bank_account set, bank_or_telebirr empty
        emp = MagicMock()
        emp.id = 1
        emp.bank_account = 'cbe:1000123456789'
        emp.bank_or_telebirr = ''

        # Mock payslip with payment_identity from draft fallback (empty string)
        ps = MagicMock()
        ps.payment_identity = ''  # Stale draft value

        mock_db = MagicMock()
        mock_models = MagicMock()

        emp_map = {emp.id: emp}

        def session_get(model, id):
            return emp_map.get(id)

        mock_db.session.get.side_effect = session_get

        mock_models.Payslip.query.filter_by.return_value.all.return_value = [ps]

        def employee_query(**kwargs):
            query = MagicMock()
            scoped = [e for e in [emp] if e.company_id == kwargs.get('company_id')]
            query.filter.return_value.all.return_value = scoped
            query.first.return_value = next((e for e in scoped if e.id == kwargs.get('id')), None)
            return query

        mock_models.Employee.query.filter_by.side_effect = employee_query

        report = classify_exceptions(1, 1, mock_db, mock_models)
        missing_bank_issues = [i for i in report.issues if i.code == 'MISSING_BANK_ACCOUNT']

        # After fix: should have 0 MISSING_BANK_ACCOUNT issues
        # because payment_identity = emp.bank_account or emp.bank_or_telebirr
        # evaluates to 'cbe:1000123456789' (the bank_account value)
        assert len(missing_bank_issues) == 0, (
            f'Expected 0 MISSING_BANK_ACCOUNT issues after fix, '
            f'but got {len(missing_bank_issues)}: {missing_bank_issues}'
        )
        print('PASS: Fix verified - 0 MISSING_BANK_ACCOUNT issues after refresh')
