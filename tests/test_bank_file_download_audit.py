"""
Bank file download audit log tests.

Tests that downloading a bank transfer file writes an AuditLog entry
recording who downloaded, which run, which bank, and which format.

The audit row belongs to a completed full response: it is written after the
WSGI server consumes the whole body, records the bank channel and format that
were actually produced, and never blocks the file when the audit store fails.
Completion is a server-side signal, not proof that the client received the file.
"""

import logging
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


def _download_logs(company_id):
    return (
        AuditLog.query.filter_by(company_id=company_id, action='bank_file_downloaded')
        .order_by(AuditLog.id.desc())
        .all()
    )


def test_bank_file_download_writes_audit_log_only_after_full_body_is_consumed(app, client, completed_run):
    """No audit row exists until the response body has been fully consumed."""
    cid = completed_run['company_id']
    uid = completed_run['owner_id']
    run_id = completed_run['run_id']

    _login(client, uid)

    resp = client.get(f'/reports/bank/{run_id}?format=csv&bank=cbe')
    assert resp.status_code == 200

    with app.app_context():
        assert _download_logs(cid) == [], 'audit row written before the full response body was consumed'

    body = resp.get_data()
    assert body.startswith(b'account_number')
    assert b'1000123456789' in body

    with app.app_context():
        logs = _download_logs(cid)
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
    assert resp.mimetype == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    assert resp.get_data().startswith(b'PK')

    with app.app_context():
        logs = _download_logs(cid)
        assert len(logs) == 1
        log = logs[0]
        assert log.details['format'] == 'xlsx'
        assert log.details['bank'] == 'cbe'
        assert log.details['employee_count'] == 1


def test_audit_records_the_recognized_bank_not_the_raw_request(app, client, completed_run):
    """A raw query value is recorded as the recognised channel it selected."""
    cid = completed_run['company_id']
    uid = completed_run['owner_id']
    run_id = completed_run['run_id']

    _login(client, uid)

    resp = client.get(f'/reports/bank/{run_id}?format=csv&bank=%20CBE%20')
    assert resp.status_code == 200
    body = resp.get_data()
    assert b'1000123456789' in body, 'the generated file is not the CBE file'

    with app.app_context():
        logs = _download_logs(cid)
        assert len(logs) == 1
        assert logs[0].details['bank'] == 'cbe'


@pytest.mark.parametrize('requested_bank', ['not-a-bank', '1000123456789', ''])
def test_audit_never_records_an_unrecognized_bank_request(app, client, completed_run, requested_bank):
    """An unrecognised request value becomes the fixed unknown channel."""
    cid = completed_run['company_id']
    uid = completed_run['owner_id']
    run_id = completed_run['run_id']

    _login(client, uid)

    resp = client.get(f'/reports/bank/{run_id}?format=csv&bank={requested_bank}')
    assert resp.status_code == 200
    body = resp.get_data()
    assert body.startswith(b'account_number')

    with app.app_context():
        logs = _download_logs(cid)
        assert len(logs) == 1
        assert logs[0].details['bank'] == 'unknown'
        if requested_bank:
            assert requested_bank not in str(logs[0].details)


def test_partial_response_does_not_write_audit_log(app, client, completed_run):
    """A 206 range response is not a completed download, even when fully read."""
    cid = completed_run['company_id']
    uid = completed_run['owner_id']
    run_id = completed_run['run_id']

    _login(client, uid)

    partial = client.get(
        f'/reports/bank/{run_id}?format=csv&bank=cbe',
        headers={'Range': 'bytes=0-9'},
    )
    assert partial.status_code == 206
    assert partial.headers['Content-Range'].startswith('bytes 0-9/')
    assert len(partial.get_data()) == 10

    with app.app_context():
        assert _download_logs(cid) == [], 'partial response wrote a download audit row'

    full = client.get(f'/reports/bank/{run_id}?format=csv&bank=cbe')
    assert full.status_code == 200
    full_body = full.get_data()
    assert full_body.startswith(b'account_number')
    assert len(full_body) > 10

    with app.app_context():
        logs = _download_logs(cid)
        assert len(logs) == 1
        assert logs[0].details['bank'] == 'cbe'


def test_audit_records_the_produced_format_when_the_request_falls_back(app, client, completed_run):
    """Only an exact 'csv' request produces CSV; anything else produces XLSX."""
    cid = completed_run['company_id']
    uid = completed_run['owner_id']
    run_id = completed_run['run_id']

    _login(client, uid)

    resp = client.get(f'/reports/bank/{run_id}?format=pdf&bank=cbe')
    assert resp.status_code == 200
    assert resp.mimetype == 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    assert resp.get_data().startswith(b'PK')

    with app.app_context():
        logs = _download_logs(cid)
        assert len(logs) == 1
        assert logs[0].details['format'] == 'xlsx'


def test_no_audit_row_when_the_run_cannot_produce_a_file(app, client, completed_run):
    """A redirect/refusal never claims a download."""
    cid = completed_run['company_id']
    uid = completed_run['owner_id']
    run_id = completed_run['run_id']

    with app.app_context():
        run = db.session.get(PayrollRun, run_id)
        run.status = 'draft'
        db.session.commit()

    _login(client, uid)

    resp = client.get(f'/reports/bank/{run_id}?format=csv&bank=cbe')
    assert resp.status_code == 302
    resp.get_data()

    with app.app_context():
        assert _download_logs(cid) == []


def test_audit_write_failure_does_not_block_the_download(app, client, completed_run, monkeypatch, caplog):
    """The file is still returned; the failed audit write is logged distinctly."""
    cid = completed_run['company_id']
    uid = completed_run['owner_id']
    run_id = completed_run['run_id']

    def _audit_store_down(*args, **kwargs):
        raise RuntimeError('audit store unavailable')

    monkeypatch.setattr('payroll_engine.reports_bp.create_audit_log', _audit_store_down)

    _login(client, uid)

    app.logger.propagate = True
    caplog.set_level(logging.ERROR, logger='payroll_engine')
    try:
        resp = client.get(f'/reports/bank/{run_id}?format=csv&bank=cbe')
        assert resp.status_code == 200
        body = resp.get_data()
    finally:
        app.logger.propagate = False

    assert body.startswith(b'account_number')
    assert b'1000123456789' in body
    assert 'AUDIT_FAILURE' in caplog.text
    assert 'bank_file_downloaded was not recorded' in caplog.text
    assert 'audit store unavailable' in caplog.text

    with app.app_context():
        assert _download_logs(cid) == []


def test_audit_and_rollback_failure_still_return_the_file(app, client, completed_run, monkeypatch, caplog):
    """Even a failing cleanup cannot turn the returned file into an error."""
    cid = completed_run['company_id']
    uid = completed_run['owner_id']
    run_id = completed_run['run_id']

    def _audit_store_down(*args, **kwargs):
        raise RuntimeError('audit store unavailable')

    def _rollback_down(*args, **kwargs):
        raise RuntimeError('connection lost')

    monkeypatch.setattr('payroll_engine.reports_bp.create_audit_log', _audit_store_down)
    monkeypatch.setattr(db.session, 'rollback', _rollback_down)

    _login(client, uid)

    app.logger.propagate = True
    caplog.set_level(logging.ERROR, logger='payroll_engine')
    try:
        resp = client.get(f'/reports/bank/{run_id}?format=csv&bank=cbe')
        assert resp.status_code == 200
        body = resp.get_data()
    finally:
        app.logger.propagate = False

    assert body.startswith(b'account_number')
    assert b'1000123456789' in body
    assert 'AUDIT_FAILURE bank_file_downloaded was not recorded' in caplog.text
    assert 'AUDIT_FAILURE bank_file_downloaded rollback also failed' in caplog.text

    with app.app_context():
        assert _download_logs(cid) == []
