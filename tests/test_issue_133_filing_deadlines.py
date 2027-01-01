"""
Issue #133: PAYE and pension filing deadlines.

Verifies the deadline-month rule (UNCONFIRMED interim rule):
  - the salary month is the Ethiopian month containing the LAST day of the
    payroll period (period_end);
  - the deadline is the last day of that Ethiopian salary month plus 30 days;
  - a company override (fixed day of the next Gregorian month) wins and is
    labelled "set by your company";
  - statutory defaults are informational ("Confirm with your tax centre") and
    carry no hardcoded 10th or 25th.

These tests fail on origin/main (hardcoded day 25 / day 10 defaults, single
date basis) and pass on this branch.
"""

import os
import sys
from datetime import date
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from payroll_engine.cockpit import build_cockpit
from payroll_engine.compliance import (
    DEFAULT_DISBURSEMENT_DAYS,
    DEFAULT_REMINDER_DAYS_BEFORE,
    FILING_DEADLINE_DAYS,
    FILING_TYPE_DEFAULTS,
    _resolve_deadline,
    get_company_deadlines,
    get_deadline_for_type,
    get_upcoming_deadlines,
)
from payroll_engine.ethiopian_calendar import ethiopian_month_end_plus_days
from payroll_engine.filing_workspace import build_filing_workspace
from payroll_engine.i18n import get_string
from payroll_engine.services.trust import get_filing_progress


class FakeCompany:
    """Minimal company mock for testing."""

    def __init__(self, deadlines=None):
        self.compliance_deadlines = deadlines


# ---------------------------------------------------------------
# Deadline month rule: last day of the period sets the salary month
# ---------------------------------------------------------------


def test_deadline_pagume_non_leap():
    """Pagume (5 days, 2018 % 4 != 3): Sep 10, 2026 is month end -> Oct 10, 2026."""
    dl = get_deadline_for_type(None, 'erca', date(2026, 9, 1), date(2026, 9, 10))
    assert dl == date(2026, 10, 10)
    assert dl == ethiopian_month_end_plus_days(date(2026, 9, 10), 30)


def test_deadline_pagume_leap():
    """Pagume 6 (leap, 2015 % 4 == 3): Sep 11, 2023 is month end -> Oct 11, 2023."""
    dl = get_deadline_for_type(None, 'pension', date(2023, 9, 1), date(2023, 9, 11))
    assert dl == date(2023, 10, 11)


def test_deadline_same_for_different_period_starts():
    """2026-12-01, 2026-12-15 and 2026-12-31 all end in Tahsas 2018 -> same deadline."""
    expected = date(2027, 2, 7)
    for start in (date(2026, 12, 1), date(2026, 12, 15), date(2026, 12, 31)):
        dl = get_deadline_for_type(None, 'erca', start, date(2026, 12, 31))
        assert dl == expected, f'start={start}: {dl} != {expected}'


# ---------------------------------------------------------------
# Company override wins and is labelled
# ---------------------------------------------------------------


def test_company_override_wins_and_is_labelled():
    company = FakeCompany({'erca': {'day': 15, 'enabled': True}})
    dl = get_deadline_for_type(company, 'erca', date(2026, 9, 10), date(2026, 9, 10))
    assert dl == date(2026, 10, 15)

    deadlines = get_company_deadlines(company)
    assert deadlines['erca']['override'] is True
    assert deadlines['erca']['day'] == 15


def test_company_no_override_not_labelled():
    company = FakeCompany({})
    deadlines = get_company_deadlines(company)
    assert deadlines['erca']['override'] is False
    assert deadlines['pension']['override'] is False


# ---------------------------------------------------------------
# Statutory default is informational only: note present, no binding
# ---------------------------------------------------------------


def test_confirm_with_tax_centre_note_present():
    note = get_string('confirm_with_tax_centre')
    assert 'Confirm with your tax centre' in note
    assert note.endswith('.')


def test_no_hardcoded_day_10_or_25_defaults():
    """Default filing types carry no static day-of-month (no 10th or 25th)."""
    for ftype in ('erca', 'pension', 'pssa'):
        assert 'day' not in FILING_TYPE_DEFAULTS[ftype], f'{ftype} has a hardcoded day'
    import payroll_engine.compliance as _c

    assert not hasattr(_c, 'DEFAULT_ERCA_FILING_DAY')
    assert not hasattr(_c, 'DEFAULT_PENSION_DEADLINE_DAY')
    assert FILING_DEADLINE_DAYS == 30


def test_statutory_not_a_binding_deadline():
    """Statutory defaults are not fed into scoring/reminders/overdue."""
    assert _resolve_deadline(None, 'pension', date(2026, 9, 10), date(2026, 9, 10)) is None
    assert _resolve_deadline(None, 'erca', date(2026, 9, 10), date(2026, 9, 10)) is None
    company = FakeCompany({'pension': {'day': 15, 'enabled': True}})
    assert _resolve_deadline(company, 'pension', date(2026, 9, 10), date(2026, 9, 10)) == date(2026, 10, 15)


def test_upcoming_deadlines_include_override_flag():
    deadlines = get_upcoming_deadlines(payroll_date='2026-09-10')
    assert deadlines['erca_deadline'] == '2026-10-10'
    assert deadlines['erca_override'] is False
    assert deadlines['pension_override'] is False


def test_disburse_default_days():
    assert DEFAULT_DISBURSEMENT_DAYS == 5
    assert DEFAULT_REMINDER_DAYS_BEFORE == 3


# ---------------------------------------------------------------
# Consumers gated on the company-override flag (Issue #133 part a)
# Each test: no override + a past statutory date ⇒ no push / no strip /
# no overdue / no red (date shown only). With an override, binding
# behaviour applies (same as origin/main).
# ---------------------------------------------------------------


def _fc_company(deadlines=None):
    company = MagicMock()
    company.id = 1
    company.name = 'Test PLC'
    company.compliance_deadlines = deadlines or {}
    return company


def _fc_run(run_date=date(2026, 12, 31), status='completed'):
    run = MagicMock()
    run.id = 1
    run.company_id = 1
    run.status = status
    run.run_date = run_date
    run.period = '2018-10'
    run.disbursement_status = None
    run.payslips = [MagicMock()]  # non-empty so the filing loop reaches the ERCA step
    return run


def _fc_emp():
    emp = MagicMock()
    emp.id = 1
    emp.employee_id = 'EMP-001'
    emp.name = 'Dawit'
    emp.company_id = 1
    emp.department = 'IT'
    emp.phone = '0911'
    emp.tin = '123'
    emp.bank_or_telebirr = '1000'
    emp.is_deleted = False
    return emp


def _fc_setup(company, run, emp):
    """MagicMock db/models for build_cockpit / build_role_cockpit / build_filing_workspace."""
    mock_db = MagicMock()
    mock_models = MagicMock()
    mock_db.session.get.return_value = company
    mock_chain = MagicMock()
    mock_chain.first.return_value = run
    mock_models.PayrollRun.query.filter_by.return_value = mock_chain
    mock_chain.filter.return_value = mock_chain
    mock_chain.order_by.return_value = mock_chain
    mock_models.Employee.query.filter_by.return_value.all.return_value = [emp]
    mock_models.Employee.query.filter_by.return_value.first.return_value = None
    mock_models.Payslip.query.filter_by.return_value.all.return_value = []
    mock_models.FilingRecord.query.filter_by.return_value.first.return_value = None
    mock_models.Leave.query.filter_by.return_value.all.return_value = []
    mock_models.LeaveBalance.query.filter_by.return_value.all.return_value = []
    return mock_db, mock_models


def test_trust_filing_progress_override_gating():
    """get_filing_progress: statutory date shown, overdue only when binding."""
    with (
        patch('payroll_engine.services.trust._resolve_deadline') as mock_resolve,
        patch('payroll_engine.services.trust.get_deadline_for_type') as mock_get,
        patch('payroll_engine.models.FilingRecord'),
        patch('payroll_engine.models.Company'),
        patch('payroll_engine.models.PayrollRun'),
    ):
        mock_get.return_value = date(2026, 1, 1)  # past statutory date (display only)
        run = _fc_run()
        company = _fc_company({})
        mock_chain = MagicMock()
        mock_chain.first.return_value = run
        import payroll_engine.models as _m

        _m.PayrollRun.query.filter_by.return_value = mock_chain
        mock_chain.filter.return_value = mock_chain
        mock_chain.order_by.return_value = mock_chain
        _m.Company.query.get.return_value = company
        _m.FilingRecord.query.filter_by.return_value.first.return_value = None

        # Phase 1: non-override → not overdue, date shown only
        mock_resolve.return_value = None
        r1 = get_filing_progress(1)
        erca1 = r1['steps'][2]
        assert erca1['status'] != 'overdue'
        assert erca1['deadline'] == '2026-01-01'
        assert r1['is_overdue'] is False

        # Phase 2: override → overdue (binding behaviour)
        mock_resolve.return_value = date(2026, 1, 1)
        r2 = get_filing_progress(1)
        erca2 = r2['steps'][2]
        assert erca2['status'] == 'overdue'
        assert r2['is_overdue'] is True


def test_cockpit_override_gating():
    """build_cockpit: no ERCA overdue attention item for non-override; overdue item for override."""
    with (
        patch('payroll_engine.cockpit.classify_exceptions'),
        patch('payroll_engine.cockpit.build_filing_workspace') as mock_filing,
        patch('payroll_engine.cockpit.compute_change_summary') as mock_change,
        patch('payroll_engine.cockpit._resolve_deadline') as mock_resolve,
        patch('payroll_engine.cockpit.get_deadline_for_type') as mock_get,
    ):
        mock_change.return_value = None
        mock_filing.return_value = MagicMock(steps=[], all_filed=False, has_overdue=False)
        mock_get.return_value = date(2026, 1, 1)
        company = _fc_company({})
        run = _fc_run()
        emp = _fc_emp()
        mock_db, mock_models = _fc_setup(company, run, emp)

        mock_resolve.return_value = None
        c1 = build_cockpit(1, mock_db, mock_models)
        assert not any('ERCA' in (i.title or '') for i in c1.attention_items)

        mock_resolve.return_value = date(2026, 1, 1)
        c2 = build_cockpit(1, mock_db, mock_models)
        assert any('ERCA' in (i.title or '') and 'overdue' in (i.title or '').lower() for i in c2.attention_items)


def test_cockpits_owner_override_gating():
    """cockpits owner view: compliance_status not red for non-override; red for override."""
    with (
        patch('payroll_engine.cockpits._resolve_deadline') as mock_resolve,
        patch('payroll_engine.cockpits.get_deadline_for_type') as mock_get,
    ):
        mock_get.return_value = date(2026, 1, 1)
        company = _fc_company({})
        run = _fc_run()
        emp = _fc_emp()
        mock_db, mock_models = _fc_setup(company, run, emp)
        from payroll_engine.cockpits import _build_owner_view

        mock_resolve.return_value = None
        v1 = _build_owner_view(1, company, run, mock_db, mock_models)
        assert v1.compliance_status != 'red'
        assert all(d['status'] != 'overdue' for d in v1.filing_deadlines)

        mock_resolve.return_value = date(2026, 1, 1)
        v2 = _build_owner_view(1, company, run, mock_db, mock_models)
        assert v2.compliance_status == 'red'


def test_filing_workspace_override_gating():
    """build_filing_workspace: ERCA not overdue for non-override; overdue for override."""
    with (
        patch('payroll_engine.filing_workspace._resolve_deadline') as mock_resolve,
        patch('payroll_engine.filing_workspace.get_deadline_for_type') as mock_get,
    ):
        mock_get.return_value = date(2026, 1, 1)
        company = _fc_company({})
        run = _fc_run()
        emp = _fc_emp()
        mock_db, mock_models = _fc_setup(company, run, emp)

        mock_resolve.return_value = None
        w1 = build_filing_workspace(1, 1, mock_db, mock_models)
        erca1 = next(s for s in w1.steps if s.name == 'ERCA Tax Filing')
        assert erca1.status != 'overdue'
        assert erca1.deadline == '2026-01-01'
        assert w1.has_overdue is False

        mock_resolve.return_value = date(2026, 1, 1)
        w2 = build_filing_workspace(1, 1, mock_db, mock_models)
        erca2 = next(s for s in w2.steps if s.name == 'ERCA Tax Filing')
        assert erca2.status == 'overdue'
        assert w2.has_overdue is True


def test_scheduled_check_deadlines_skips_non_override():
    """check_deadlines_and_notify: no push for non-override; push for override."""
    with (
        patch('payroll_engine.scheduled.notify_deadline_approaching') as mock_notify,
        patch('payroll_engine.scheduled.get_upcoming_deadlines') as mock_upcoming,
        patch('payroll_engine.scheduled.get_company_deadlines') as mock_get_company,
        patch('payroll_engine.scheduled._get_company_owners') as mock_owners,
        patch('payroll_engine.scheduled._claim_daily_reminder', return_value='claim-key'),
        patch('payroll_engine.models.PayrollRun') as mock_payrollrun,
        patch('payroll_engine.models.Company') as mock_company,
    ):
        company = MagicMock()
        company.id = 1
        company.compliance_deadlines = {}
        owner = MagicMock()
        owner.id = 1
        owner.email = 'owner@example.com'
        run = MagicMock()
        run.run_date = date(2026, 12, 31)
        mock_company.query.all.return_value = [company]
        mock_chain = MagicMock()
        mock_chain.first.return_value = run
        mock_payrollrun.query.filter_by.return_value = mock_chain
        mock_chain.order_by.return_value = mock_chain
        mock_owners.return_value = [owner]
        mock_get_company.return_value = {'_reminder_days_before': 3, 'pension': {'label': 'Pension Remittance'}}

        # Phase 1: only statutory (non-override) deadlines → no push
        mock_upcoming.return_value = {
            'erca_days_left': -5,
            'erca_override': False,
            'pension_days_left': 2,
            'pension_override': False,
        }
        import payroll_engine.scheduled as _sched

        _sched.check_deadlines_and_notify()
        assert mock_notify.call_count == 0

        # Phase 2: override pension due soon → push
        mock_upcoming.return_value = {
            'erca_days_left': -5,
            'erca_override': False,
            'pension_days_left': 2,
            'pension_override': True,
        }
        mock_notify.reset_mock()
        _sched.check_deadlines_and_notify()
        assert mock_notify.call_count == 1
        assert mock_notify.call_args.kwargs['deadline_name'] == 'Pension Remittance'
        assert mock_notify.call_args.kwargs['company_id'] == 1


def test_inject_deadline_strip_skips_non_override():
    """inject_deadline_strip: no strip for non-override; strip for override."""
    os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 32)
    os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
    from payroll_engine import create_app

    app = create_app()
    processors = app.template_context_processors.get(None, [])
    strip_fn = None
    for p in processors:
        if getattr(p, '__name__', '') == 'inject_deadline_strip':
            strip_fn = p
            break
    assert strip_fn is not None

    company = MagicMock()
    company.id = 1
    company.compliance_deadlines = {}
    run = MagicMock()
    run.run_date = date(2026, 12, 31)

    with app.test_request_context('/?run_id=1'):
        from flask import session as flask_session

        flask_session.clear()
        cur_user = MagicMock()
        cur_user.is_authenticated = True
        cur_user.company_id = 1

        with (
            patch('payroll_engine.compliance.get_upcoming_deadlines') as mock_upcoming,
            patch('payroll_engine.compliance.get_company_deadlines') as mock_get_company,
            patch('payroll_engine.compliance.period_bounds') as mock_period,
            patch('payroll_engine.db') as mock_db,
            patch('payroll_engine.payroll_periods.select_completed_payroll_run') as mock_select,
            patch('flask_login.current_user', cur_user),
        ):
            mock_select.return_value = run
            mock_db.session.get.return_value = company
            mock_get_company.return_value = {'_reminder_days_before': 3}
            mock_period.return_value = (date(2026, 12, 1), date(2026, 12, 31))

            # Phase 1: only statutory (non-override) deadlines → no strip
            mock_upcoming.return_value = {
                'erca_days_left': -5,
                'erca_override': False,
                'pension_days_left': 2,
                'pension_override': False,
                'disbursement_days_left': 20,
                'disbursement_override': True,
            }
            result = strip_fn()
            assert result.get('deadline_strip') is None

            # Phase 2: override erca due soon → strip present
            mock_upcoming.return_value = {
                'erca_days_left': 2,
                'erca_override': True,
                'pension_days_left': 2,
                'pension_override': False,
                'disbursement_days_left': 20,
                'disbursement_override': True,
            }
            result = strip_fn()
            assert result.get('deadline_strip') is not None
            assert result['deadline_strip']['ftype'] == 'erca'
