"""
Bank file download audit log tests.

Tests that downloading a bank transfer file writes an AuditLog entry
recording who downloaded, which run, which bank, and which format.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from payroll_engine import create_app, db
from payroll_engine.models import (
    AuditLog,
    Company,
    Employee,
    PayrollRun,
    Payslip,
    User,
)

PERIOD_YEAR = 2026


@pytest.fixture
def app():
    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def client(app):
    return app.test_client()


def _login(client, user_id):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user_id)
        sess['_fresh'] = True


@pytest.fixture
def completed_run(app):
    """Create a completed payroll run with one employee and one payslip."""
    with app.app_context():
        company = Company(name='BankTest PLC')
        db.session.add(company)
        db.session.commit()

        owner = User(
            phone='0911000111',
            company_id=company.id,
            role='owner',
            email='owner@banktest.test',
        )
        owner.set_password('Test1234!')
        db.session.add(owner)
        db.session.commit()

        emp = Employee(
            employee_id='EMP001',
            name='Abebe Kebede',
            basic_salary=10000,
            allowances=3000,
            bank_or_telebirr='cbe:1000123456789',
            company_id=company.id,
        )
        db.session.add(emp)
        db.session.commit()

        run = PayrollRun(
            company_id=company.id,
            period=f'{PERIOD_YEAR}-09',
            status='completed',
            run_date=__import__('datetime').date(PERIOD_YEAR, 9, 1),
            approved_by=owner.id,
        )
        db.session.add(run)
        db.session.commit()

        payslip = Payslip(
            payroll_run_id=run.id,
            employee_id=emp.id,
            company_id=company.id,
            gross_salary=13000,
            tax=0,
            employee_pension=700,
            employer_pension=1100,
            net_pay=12300,
            calculation_context={
                'payment_snapshot': {
                    'id': 'EMP001',
                    'name': 'Abebe Kebede',
                    'bank': 'cbe:1000123456789',
                    'net': '12300',
                }
            },
        )
        db.session.add(payslip)
        db.session.commit()

        return {
            'company_id': company.id,
            'owner_id': owner.id,
            'run_id': run.id,
            'emp_id': emp.id,
        }


def test_bank_file_download_writes_audit_log(app, client, completed_run):
    """Downloading a bank file creates an AuditLog entry."""
    cid = completed_run['company_id']
    uid = completed_run['owner_id']
    run_id = completed_run['run_id']

    _login(client, uid)

    resp = client.get(f'/reports/bank/{run_id}?format=csv&bank=cbe')
    assert resp.status_code == 200

    with app.app_context():
        logs = (
            AuditLog.query.filter_by(company_id=cid, action='bank_file_downloaded').order_by(AuditLog.id.desc()).all()
        )
        assert len(logs) == 1
        log = logs[0]
        assert log.user_id == uid
        assert log.details['run_id'] == run_id
        assert log.details['bank'] == 'cbe'
        assert log.details['format'] == 'csv'
        assert log.details['employee_count'] == 1


def test_bank_file_download_xlsx_writes_audit_log(app, client, completed_run):
    """XLSX bank file download also writes an AuditLog entry."""
    cid = completed_run['company_id']
    uid = completed_run['owner_id']
    run_id = completed_run['run_id']

    _login(client, uid)

    resp = client.get(f'/reports/bank/{run_id}?format=xlsx&bank=cbe')
    assert resp.status_code == 200

    with app.app_context():
        logs = (
            AuditLog.query.filter_by(company_id=cid, action='bank_file_downloaded').order_by(AuditLog.id.desc()).all()
        )
        assert len(logs) == 1
        log = logs[0]
        assert log.details['format'] == 'xlsx'
        assert log.details['bank'] == 'cbe'
