"""Refresh review must re-read the bank from current Employee rows.

Real database, real classify_exceptions, no mocks. The review run is a
spreadsheet run in status 'review' with only a PayrollDraft (no payslips), the
state the Refresh review button works on. The draft row keeps a stale blank
bank; the Employee row is what the user edited afterwards.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from datetime import date

import pytest

import payroll_engine.models as models
from payroll_engine import create_app, db
from payroll_engine.exceptions import classify_exceptions
from payroll_engine.models import Company, Employee, PayrollDraft, PayrollRun

BANK = 'cbe:1000123456789'


@pytest.fixture
def app():
    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        yield app
        db.drop_all()


def _review_codes(draft_bank, bank_account, bank_or_telebirr, refresh=False):
    company = Company(name='RefreshCo')
    db.session.add(company)
    db.session.flush()
    db.session.add(
        Employee(
            employee_id='E001',
            name='Abebe Kebede',
            phone='0911234567',
            basic_salary=10000,
            allowances=0,
            company_id=company.id,
            bank_account=bank_account,
            bank_or_telebirr=bank_or_telebirr,
            tin='1234567890',
            department='Finance',
        )
    )
    run = PayrollRun(company_id=company.id, run_date=date.today(), status='review', source='spreadsheet')
    run.generate_period()
    db.session.add(run)
    db.session.flush()
    row = {
        'id': 'E001',
        'name': 'Abebe Kebede',
        'basic': 10000,
        'allowances': 0,
        'gross': 10000,
        'tax': 1000,
        'pension_employee': 700,
        'pension_employer': 1100,
        'net': 8300,
        'bank': draft_bank,
        'tin': '1234567890',
    }
    db.session.add(PayrollDraft(payroll_run_id=run.id, company_id=company.id, employee_data=[row]))
    db.session.commit()
    report = classify_exceptions(run.id, company.id, db, models, refresh=refresh)
    return [issue.code for issue in report.issues]


@pytest.mark.parametrize('draft_bank', ['', '   ', None])
def test_bank_account_added_after_review_clears_blocker(app, draft_bank):
    """(a) Bank added through the edit form (bank_account only) clears the stale blocker on Refresh."""
    assert 'MISSING_BANK_ACCOUNT' not in _review_codes(draft_bank, BANK, '', refresh=True)


def test_legacy_bank_column_clears_blocker(app):
    """(b) The legacy bank_or_telebirr column still counts on Refresh."""
    assert 'MISSING_BANK_ACCOUNT' not in _review_codes('', '', BANK, refresh=True)


@pytest.mark.parametrize('draft_bank', ['', '   ', None])
def test_employee_without_any_bank_stays_blocked(app, draft_bank):
    """(c) Both employee fields empty: the blocker must remain."""
    assert 'MISSING_BANK_ACCOUNT' in _review_codes(draft_bank, '', '')


def test_whitespace_only_employee_bank_stays_blocked(app):
    """(d) Whitespace is not a bank account."""
    assert 'MISSING_BANK_ACCOUNT' in _review_codes('   ', '   ', '   ')


def test_plain_view_stays_frozen_after_repair_clears_on_refresh(app):
    """A saved blank-bank review stays frozen on a plain view after the Employee
    bank is repaired, and the Missing bank account blocker clears after Refresh.
    """
    # Saved review has a blank draft bank; the Employee row is then repaired.
    frozen = _review_codes('', BANK, '', refresh=False)
    assert 'MISSING_BANK_ACCOUNT' in frozen

    # Refresh re-reads the bank from the current Employee row.
    refreshed = _review_codes('', BANK, '', refresh=True)
    assert 'MISSING_BANK_ACCOUNT' not in refreshed
