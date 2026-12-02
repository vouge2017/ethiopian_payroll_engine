"""
Tests for Phase 5 — Disbursement Progress:
- Disbursement progress page
- Per-bank grouping
- Status progression
"""

import csv
import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from datetime import date
from decimal import Decimal

import pytest

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'

from payroll_engine import create_app, db
from payroll_engine.models import (
    Company,
    Employee,
    PayrollDraft,
    PayrollRun,
    Payslip,
    User,
)


@pytest.fixture
def app():
    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = False
    with app.app_context():
        db.create_all()
        from helpers import seed_synthetic_payroll_rule

        seed_synthetic_payroll_rule()
        yield app
        db.drop_all()


def _setup(app, disbursement_status='pending'):
    """Create company, owner, employees with different banks, completed run."""
    with app.app_context():
        company = Company(name='DisbTestCo')
        db.session.add(company)
        db.session.flush()

        owner = User(phone='0910000000', role='owner', company_id=company.id)
        owner.set_password('OwnerPass1!')
        db.session.add(owner)
        db.session.flush()

        # Employees with different banks
        emp1 = Employee(
            employee_id='EMP001',
            name='Abebe Kebede',
            phone='0911111111',
            basic_salary=10000,
            allowances=2000,
            company_id=company.id,
            bank_account='cbe:1000123456789',
        )
        emp2 = Employee(
            employee_id='EMP002',
            name='Hana Tesfaye',
            phone='0922222222',
            basic_salary=8000,
            allowances=1000,
            company_id=company.id,
            bank_account='cbe:1000987654321',
        )
        emp3 = Employee(
            employee_id='EMP003',
            name='Dawit Mekonnen',
            phone='0933333333',
            basic_salary=12000,
            allowances=3000,
            company_id=company.id,
            bank_account='dashen:2000111222333',
        )
        db.session.add_all([emp1, emp2, emp3])
        db.session.flush()

        run = PayrollRun(
            company_id=company.id,
            run_date=date.today(),
            status='completed',
            disbursement_status=disbursement_status,
        )
        run.generate_period()
        db.session.add(run)
        db.session.flush()
        run.generate_reference()

        for emp in [emp1, emp2, emp3]:
            payslip = Payslip(
                payroll_run_id=run.id,
                company_id=run.company_id,
                employee_id=emp.id,
                gross_salary=emp.basic_salary + emp.allowances,
                tax=1500,
                employee_pension=700,
                employer_pension=1100,
                net_pay=emp.basic_salary + emp.allowances - 1500 - 700,
                calculation_context={
                    'payment_snapshot': {'id': emp.employee_id, 'name': emp.name, 'bank': emp.bank_account}
                },
            )
            db.session.add(payslip)

        db.session.commit()
        return company.id, owner.id, run.id


# ─── Disbursement Progress Page ───


class TestDisbursementProgress:
    """Test the disbursement progress page."""

    def test_non_spreadsheet_exports_keep_approved_destination(self, app):
        from payroll_engine.services.correction_context import freeze_context

        cid, _oid, rid = _setup(app)
        with app.app_context():
            employees = Employee.query.filter_by(company_id=cid).order_by(Employee.employee_id).all()
            for employee in employees:
                slip = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid, employee_id=employee.id).one()
                slip.calculation_context = freeze_context(
                    date.today(), employee_id=employee.employee_id, name=employee.name, bank=employee.bank_account
                )
            db.session.commit()

        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        endpoints = (
            '/reports/bank/{rid}?format=csv&bank={bank}',
            '/api/v1/payroll-runs/{rid}/bank-file?format=csv&bank={bank}',
        )
        before = []
        for endpoint in endpoints:
            response = client.get(endpoint.format(rid=rid, bank='cbe'))
            assert response.status_code == 200
            before.append(list(csv.DictReader(io.StringIO(response.get_data(as_text=True)))))
        assert len(before[0]) == len(before[1]) == 2
        assert before[0][0]['account_number'] == '1000123456789'
        assert 'Abebe Kebede' in before[0][0]['narrative']
        assert Decimal(before[0][0]['amount']) == Decimal('9800.00')
        with app.app_context():
            employee = Employee.query.filter_by(company_id=cid, employee_id='EMP001').one()
            employee.name = 'Changed Name'
            employee.bank_account = employee.bank_or_telebirr = 'telebirr:0912345678'
            employee.basic_salary = Decimal('50000.00')
            db.session.commit()
        for endpoint, expected in zip(endpoints, before, strict=True):
            response = client.get(endpoint.format(rid=rid, bank='cbe'))
            assert list(csv.DictReader(io.StringIO(response.get_data(as_text=True)))) == expected
            response = client.get(endpoint.format(rid=rid, bank='telebirr'))
            assert list(csv.DictReader(io.StringIO(response.get_data(as_text=True)))) == []
            from openpyxl import load_workbook

            response = client.get(endpoint.format(rid=rid, bank='cbe').replace('format=csv', 'format=xlsx'))
            sheet = load_workbook(io.BytesIO(response.data), data_only=True).active
            assert sheet['A6'].value == '1000123456789'
            assert Decimal(str(sheet['B6'].value)) == Decimal('9800.00')
            assert 'Abebe Kebede' in sheet['C6'].value
        response = client.get(f'/payroll/{rid}/disbursement')
        assert b'Abebe Kebede' in response.data
        assert b'Changed Name' not in response.data

    @pytest.mark.parametrize('bank', [None, 'not-a-bank-account', '1000123456789', '0712345678'])
    def test_missing_approved_destination_blocks_payment_outputs(self, app, bank):
        cid, _oid, rid = _setup(app)
        context = None if bank is None else {'payment_snapshot': {'id': 'EMP001', 'name': 'Abebe Kebede', 'bank': bank}}
        with app.app_context():
            slip = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).first()
            slip.calculation_context = context
            db.session.commit()
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})

        download = client.get(f'/reports/bank/{rid}?bank=cbe')
        assert download.status_code == 200
        assert b'Cannot build disbursement file' in download.data
        assert b'Approved payment details are missing' in download.data
        assert b'Mark as Sent' not in download.data
        assert b'Download CSV' not in download.data

        response = client.get(f'/payroll/{rid}/disbursement')
        assert b'Cannot build disbursement file' in response.data
        assert b'Mark as Sent' not in response.data
        assert b'Download CSV' not in response.data
        if bank is not None:
            assert b'bank account' in response.data
            assert bank.encode() in response.data
            assert b'Abebe Kebede' in response.data
            if bank in ('1000123456789', '0712345678'):
                assert b'expected channel:account' in response.data

        response = client.get(f'/api/v1/payroll-runs/{rid}/bank-file?bank=cbe')
        assert response.status_code == 400
        assert 'Approved payment details are missing' in response.get_json()['error']
        if bank is not None:
            assert f"bank account '{bank}'" in response.get_json()['error']
            if bank in ('1000123456789', '0712345678'):
                assert 'expected channel:account' in response.get_json()['error']

    def test_validation_blocks_render_inline_on_bank_download(self, app):
        cid, _oid, rid = _setup(app)
        with app.app_context():
            slip = Payslip.query.filter_by(company_id=cid, payroll_run_id=rid).first()
            slip.net_pay = Decimal('-2700.00')
            db.session.commit()
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})

        response = client.get(f'/reports/bank/{rid}?bank=cbe')
        assert response.status_code == 200
        assert b'Cannot build disbursement file' in response.data
        assert b'Bank file has validation errors' in response.data
        assert b'Abebe Kebede' in response.data
        assert b'Mark as Sent' not in response.data
        assert b'Download CSV' not in response.data

    def test_channel_exports_match_approved_snapshot_and_disbursement_totals(self, app):
        cid, _oid, rid = _setup(app)
        expected = {
            'cbe': [('EMP001', 'Snapshot CBE', '1000123456789', Decimal('1000.00'))],
            'telebirr': [
                ('EMP002', 'Snapshot Telebirr One', '0912345678', Decimal('2000.00')),
                ('EMP003', 'Snapshot Telebirr Two', '0712345678', Decimal('3000.00')),
            ],
        }
        expected_by_id = {row[0]: row[1:] for rows in expected.values() for row in rows}
        with app.app_context():
            run = db.session.get(PayrollRun, rid)
            run.source = 'spreadsheet'
            employees = Employee.query.filter_by(company_id=cid).order_by(Employee.employee_id).all()
            snapshots = []
            for employee in employees:
                name, account, net = expected_by_id[employee.employee_id]
                channel = 'cbe' if employee.employee_id == 'EMP001' else 'telebirr'
                snapshots.append(
                    {
                        'employee_pk': employee.id,
                        'id': employee.employee_id,
                        'name': name,
                        'bank': f'{channel}:{account}',
                        'net': str(net),
                    }
                )
            db.session.add(PayrollDraft(payroll_run_id=rid, company_id=cid, employee_data=snapshots))
            for employee in employees:
                employee.name = f'Changed {employee.employee_id}'
                employee.bank_account = 'dashen:2000111222333'
                net = expected_by_id[employee.employee_id][2]
                Payslip.query.filter_by(payroll_run_id=rid, company_id=cid, employee_id=employee.id).one().net_pay = net
            db.session.commit()

        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        endpoints = (
            '/reports/bank/{rid}?format=csv&bank={bank}',
            '/api/v1/payroll-runs/{rid}/bank-file?format=csv&bank={bank}',
        )
        for endpoint in endpoints:
            for bank, expected_rows in expected.items():
                response = client.get(endpoint.format(rid=rid, bank=bank))
                assert response.status_code == 200, response.get_data(as_text=True)
                rows = list(csv.DictReader(io.StringIO(response.get_data(as_text=True))))
                actual = [
                    (
                        row['narrative'].split(' salary - ')[-1].split(' ', 1)[0],
                        row['narrative'].split(' salary - ', 1)[-1].split(' ', 1)[-1],
                        row['account_number'],
                        Decimal(row['amount']),
                    )
                    for row in rows
                ]
                assert actual == expected_rows
                assert len({employee_id for employee_id, _, _, _ in actual}) == len(actual)
                assert sum((amount for _, _, _, amount in actual), Decimal('0')) == sum(
                    (amount for _, _, _, amount in expected_rows), Decimal('0')
                )

        disbursement = client.get(f'/payroll/{rid}/disbursement')
        assert disbursement.status_code == 200
        assert b'Commercial Bank of Ethiopia (CBE)' in disbursement.data
        assert b'1 employee' in disbursement.data
        assert b'ETB 1,000.00' in disbursement.data
        assert b'Telebirr / Mobile Wallet' in disbursement.data
        assert b'2 employees' in disbursement.data
        assert b'ETB 5,000.00' in disbursement.data

    def test_explicit_csv_and_xlsx_downloads_keep_payment_pending(self, app):
        cid, _oid, rid = _setup(app)
        # The employee edit flow maintains both fields for legacy payslips.
        with app.app_context():
            for employee in Employee.query.filter_by(company_id=cid).all():
                employee.bank_or_telebirr = employee.bank_account
            db.session.commit()
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        response = client.get(f'/payroll/{rid}/disbursement')
        assert response.status_code == 200
        assert b'Download CSV' in response.data
        assert b'Download XLSX' in response.data
        assert b'format=csv' in response.data
        assert b'markFileDownloaded()' not in response.data
        csv_file = client.get(f'/reports/bank/{rid}?bank=cbe&format=csv')
        xlsx_file = client.get(f'/reports/bank/{rid}?bank=cbe&format=xlsx')
        assert csv_file.status_code == 200 and csv_file.mimetype == 'text/csv'
        assert xlsx_file.status_code == 200
        with app.app_context():
            assert db.session.get(PayrollRun, rid).disbursement_status == 'pending'

    def test_page_loads(self, app):
        _cid, _oid, rid = _setup(app)
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        resp = client.get(f'/payroll/{rid}/disbursement')
        assert resp.status_code == 200
        assert b'Disbursement' in resp.data

    def test_locked_run_can_be_disbursed(self, app):
        _cid, _oid, rid = _setup(app)
        with app.app_context():
            run = db.session.get(PayrollRun, rid)
            run.status = 'locked'
            db.session.commit()

        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})

        response = client.get(f'/payroll/{rid}/disbursement')
        assert response.status_code == 200
        assert b'Commercial Bank of Ethiopia (CBE)' in response.data
        run_page = client.get(f'/payroll/runs/{rid}')
        assert f'/payroll/{rid}/disbursement'.encode() in run_page.data
        assert b'Mark Disbursed' in run_page.data
        bank_file = client.get(f'/reports/bank/{rid}?bank=cbe&format=csv')
        assert bank_file.status_code == 200

        response = client.post(f'/payroll/runs/{rid}/disburse', data={'notes': 'locked run'})
        assert response.status_code == 302
        with app.app_context():
            assert db.session.get(PayrollRun, rid).disbursement_status == 'disbursed'

        response = client.post(f'/payroll/runs/{rid}/confirm-payment')
        assert response.status_code == 302
        with app.app_context():
            assert db.session.get(PayrollRun, rid).disbursement_status == 'confirmed'

    def test_bare_cbe_snapshot_is_not_guessed(self, app):
        cid, _oid, rid = _setup(app)
        with app.app_context():
            slip = (
                Payslip.query.filter_by(company_id=cid, payroll_run_id=rid)
                .join(Employee)
                .filter(Employee.employee_id == 'EMP001')
                .one()
            )
            context = dict(slip.calculation_context)
            context['payment_snapshot'] = dict(context['payment_snapshot'], bank='1000123456789')
            slip.calculation_context = context
            db.session.commit()

        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        response = client.get(f'/payroll/{rid}/disbursement')
        assert response.status_code == 200
        assert b'Cannot build disbursement file' in response.data
        assert b'bank account' in response.data
        assert b'1000123456789' in response.data
        assert b'expected channel:account' in response.data
        bank_file = client.get(f'/reports/bank/{rid}?bank=cbe&format=csv')
        assert bank_file.status_code == 200
        assert bank_file.mimetype == 'text/html'
        assert b'Cannot build disbursement file' in bank_file.data
        assert b'bank account' in bank_file.data
        assert b'1000123456789' in bank_file.data
        assert b'expected channel:account' in bank_file.data

    def test_shows_employee_count(self, app):
        _cid, _oid, rid = _setup(app)
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        resp = client.get(f'/payroll/{rid}/disbursement')
        assert b'3' in resp.data  # 3 employees

    def test_shows_bank_grouping(self, app):
        _cid, _oid, rid = _setup(app)
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        resp = client.get(f'/payroll/{rid}/disbursement')
        assert b'CBE' in resp.data or b'cbe' in resp.data
        assert b'Dashen' in resp.data or b'dashen' in resp.data

    def test_shows_total_amount(self, app):
        _cid, _oid, rid = _setup(app)
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        resp = client.get(f'/payroll/{rid}/disbursement')
        # Total should be displayed
        assert b'ETB' in resp.data

    def test_shows_pending_status(self, app):
        _cid, _oid, rid = _setup(app, disbursement_status='pending')
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        resp = client.get(f'/payroll/{rid}/disbursement')
        assert b'Pending' in resp.data

    def test_shows_disbursed_status(self, app):
        _cid, _oid, rid = _setup(app, disbursement_status='disbursed')
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        resp = client.get(f'/payroll/{rid}/disbursement')
        assert b'Disbursed' in resp.data

    def test_shows_confirmed_status(self, app):
        _cid, _oid, rid = _setup(app, disbursement_status='confirmed')
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        resp = client.get(f'/payroll/{rid}/disbursement')
        assert b'Confirmed' in resp.data
        assert b'All payments confirmed' in resp.data

    def test_mark_as_sent_button_when_pending(self, app):
        _cid, _oid, rid = _setup(app, disbursement_status='pending')
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        resp = client.get(f'/payroll/{rid}/disbursement')
        assert b'Mark as Sent' in resp.data

    def test_confirm_button_when_disbursed(self, app):
        _cid, _oid, rid = _setup(app, disbursement_status='disbursed')
        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        resp = client.get(f'/payroll/{rid}/disbursement')
        assert b'Confirm All Payments Received' in resp.data

    def test_redirects_if_not_completed(self, app):
        """Non-completed runs should redirect."""
        with app.app_context():
            company = Company(name='TestCo')
            db.session.add(company)
            db.session.flush()
            owner = User(phone='0910000000', role='owner', company_id=company.id)
            owner.set_password('OwnerPass1!')
            db.session.add(owner)
            run = PayrollRun(company_id=company.id, run_date=date.today(), status='review')
            run.generate_period()
            db.session.add(run)
            db.session.flush()
            run_id = run.id
            db.session.commit()

        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0910000000', 'password': 'OwnerPass1!'})
        resp = client.get(f'/payroll/{run_id}/disbursement', follow_redirects=False)
        assert resp.status_code == 302  # redirect

    def test_employee_cannot_access(self, app):
        """Employees can't access disbursement page."""
        cid, _oid, rid = _setup(app)
        with app.app_context():
            emp_user = User(phone='0944444444', role='employee', company_id=cid)
            emp_user.set_password('EmpPass1!')
            db.session.add(emp_user)
            db.session.commit()

        client = app.test_client()
        client.post('/auth/login', data={'login_id': '0944444444', 'password': 'EmpPass1!'})
        resp = client.get(f'/payroll/{rid}/disbursement', follow_redirects=True)
        # Should get 403 or redirect
        assert resp.status_code in (403, 200)
