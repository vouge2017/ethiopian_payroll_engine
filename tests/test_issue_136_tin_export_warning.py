"""Issue #136: missing-TIN warning must be visible on Reports and at download.

The approved payslip is the source of truth for the TIN (#56 rule). These tests
read the Reports page, the ERCA warning page and the downloaded workbook after
changing the live employee record, and assert the frozen TIN still governs.
"""

import io
import os
import sys

import openpyxl
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'

from test_missing_tin_confirm import _approve, _client, _seed_approval

from payroll_engine import db
from payroll_engine.models import Employee


@pytest.fixture
def app():
    from payroll_engine import create_app

    os.environ['FLASK_ENV'] = 'testing'
    app = create_app()
    app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
    )
    with app.app_context():
        from helpers import seed_synthetic_payroll_rule

        db.create_all()
        seed_synthetic_payroll_rule()
        yield app
        db.session.remove()
        db.drop_all()


def _reports_page(client, run_id):
    response = client.get(f'/reports?run_id={run_id}')
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_data(as_text=True)


def _workbook_values(data):
    workbook = openpyxl.load_workbook(io.BytesIO(data))
    return [str(cell.value) for row in workbook.active.iter_rows() for cell in row if cell.value is not None]


def test_reports_page_shows_persistent_notice_naming_blank_frozen_tin_employee(app):
    company_id, user_id, run_id, _ = _seed_approval(app, ['TIN-001', ''])
    client = _client(app, company_id, user_id)
    _approve(client, run_id, confirm=True)

    body = _reports_page(client, run_id)

    assert 'data-testid="missing-tin-notice"' in body
    assert 'Person2 Test' in body
    assert 'EMP002' in body
    assert 'will not pass eTax' in body
    # A persistent notice next to the export link, not a queued flash toast.
    assert body.index('data-testid="missing-tin-notice"') < body.index('ERCA Tax Report')
    assert 'flash-toast d-none' not in body


def test_no_notice_when_every_frozen_tin_is_present(app):
    company_id, user_id, run_id, _ = _seed_approval(app, ['TIN-001', 'TIN-002'])
    client = _client(app, company_id, user_id)
    _approve(client, run_id, confirm=False)

    body = _reports_page(client, run_id)

    assert 'data-testid="missing-tin-notice"' not in body
    assert 'Missing TIN in this tax report' not in body

    export = client.get(f'/reports/erca/{run_id}')
    assert export.status_code == 200
    assert export.mimetype.endswith('spreadsheetml.sheet')


def test_erca_download_warns_then_still_returns_a_workbook_with_blank_tin(app):
    company_id, user_id, run_id, _ = _seed_approval(app, ['TIN-001', ''])
    client = _client(app, company_id, user_id)
    _approve(client, run_id, confirm=True)

    warning = client.get(f'/reports/erca/{run_id}')
    assert warning.status_code == 200

    warning_body = warning.get_data(as_text=True)
    assert 'data-testid="missing-tin-notice"' in warning_body
    assert 'data-testid="missing-tin-continue"' in warning_body
    assert 'Person2 Test' in warning_body

    export = client.get(f'/reports/erca/{run_id}?confirmed=1')
    assert export.status_code == 200
    assert export.mimetype.endswith('spreadsheetml.sheet')
    assert export.data


def test_tin_edit_after_approval_does_not_change_notice_or_export(app):
    company_id, user_id, run_id, _ = _seed_approval(app, [''])
    client = _client(app, company_id, user_id)
    _approve(client, run_id, confirm=True)

    with app.app_context():
        employee = Employee.query.filter_by(company_id=company_id).one()
        employee.tin = 'LATE-TIN-999'
        db.session.commit()

    body = _reports_page(client, run_id)
    assert 'data-testid="missing-tin-notice"' in body
    assert 'Person1 Test' in body

    warning = client.get(f'/reports/erca/{run_id}')
    assert warning.status_code == 200
    assert 'data-testid="missing-tin-notice"' in warning.get_data(as_text=True)

    export = client.get(f'/reports/erca/{run_id}?confirmed=1')
    assert export.status_code == 200
    assert 'LATE-TIN-999' not in _workbook_values(export.data)


def test_new_export_notice_copy_exists_in_english_amharic_and_oromo(app):
    from payroll_engine.i18n import STRINGS, STRINGS_EN, get_string
    from payroll_engine.i18n_om import STRINGS_OM

    keys = (
        'missing_tin_export_warning_title',
        'missing_tin_export_warning_body',
        'missing_tin_export_continue',
    )
    for key in keys:
        assert STRINGS.get(key), f'Missing Amharic copy for {key}'
        assert STRINGS_EN.get(key), f'Missing English copy for {key}'
        assert STRINGS_OM.get(key), f'Missing Afaan Oromoo copy for {key}'
        assert get_string(key, 'en') == STRINGS_EN[key]
        assert get_string(key, 'am') == STRINGS[key]
        assert get_string(key, 'om') == STRINGS_OM[key]
