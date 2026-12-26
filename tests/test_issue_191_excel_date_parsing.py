"""Issue #191 review fix: unreadable file start dates must not drop saved employees.

All people, companies and amounts in this file are synthetic test data.
"""

import os
import sys
from datetime import date
from decimal import Decimal
from io import BytesIO

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')
os.environ.setdefault('DB_ENCRYPTION_KEY', '0' * 64)

from payroll_engine import create_app, db
from payroll_engine.models import Company, Employee, PayrollDraft, PayrollRun, TaxRule, User, UserCompany

RULES = {
    'brackets': [
        {'max': 2000, 'rate': '0'},
        {'max': 4000, 'rate': '0.15'},
        {'max': 7000, 'rate': '0.20'},
        {'max': 10000, 'rate': '0.25'},
        {'max': 14000, 'rate': '0.30'},
        {'max': None, 'rate': '0.35'},
    ],
    'personal_relief': 0,
    'pension': {'employee_rate': '0.07', 'employer_rate': '0.11'},
}
PASSWORD = 'Test1234!'


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///:memory:')
    monkeypatch.setenv('UPLOAD_FOLDER', str(tmp_path))
    monkeypatch.setattr('payroll_engine.services.proactive.send_compliance_nudges', lambda *a, **k: [])
    application = create_app()
    application.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
        UPLOAD_FOLDER=str(tmp_path),
    )
    with application.app_context():
        db.create_all()
        db.session.add(
            TaxRule(
                version_name='issue-191-date-synthetic-rule',
                effective_date=date(1900, 1, 1),
                status='active',
                rules_json=RULES,
            )
        )
        db.session.commit()
        yield application
        db.session.remove()
        db.drop_all()


def _seed_company(app):
    with app.app_context():
        company = Company(name='Issue 191 Date Synthetic PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, email='issue191-date-owner@example.invalid', role='owner')
        owner.set_password(PASSWORD)
        db.session.add(owner)
        db.session.flush()
        db.session.add(UserCompany(user_id=owner.id, company_id=company.id, role='owner'))
        db.session.commit()
        return company.id, owner.id


def _add_employee(app, company_id, employee_id='DATE-SAVED'):
    with app.app_context():
        employee = Employee(
            company_id=company_id,
            employee_id=employee_id,
            name='Synthetic Date Saved',
            start_date=date(2024, 1, 15),
            basic_salary=Decimal('10000'),
            allowances=Decimal('0'),
            employee_type='monthly',
            tin='1234567890',
            bank_or_telebirr='cbe:1000123456789',
        )
        db.session.add(employee)
        db.session.commit()
        return employee.id


def _client(app, company_id, user_id):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id
    return client


def _csv(employee_id, start_date):
    return (
        'employee_id,name,basic_salary,allowances,tin,bank_or_telebirr,start_date\n'
        f'{employee_id},Synthetic Date Saved,10000,0,1234567890,bank:cbe,{start_date}\n'
    ).encode()


def _flash_text(client):
    with client.session_transaction() as session:
        return ' | '.join(message for _, message in session.get('_flashes', []))


@pytest.mark.parametrize('bad_date', ['15/01/2024', '1/15/2024'])
def test_preview_ignores_unreadable_file_date_for_saved_employee_and_warns(app, bad_date):
    company_id, user_id = _seed_company(app)
    _add_employee(app, company_id)
    client = _client(app, company_id, user_id)

    response = client.post(
        '/payroll/api/preview', data={'file': (BytesIO(_csv('DATE-SAVED', bad_date)), 'synthetic.csv')}
    )
    data = response.get_json()

    assert response.status_code == 200, data
    assert data['ok'] is True
    assert [row['id'] for row in data['employees']] == ['DATE-SAVED']
    assert data['excluded_employees'] == []
    ignored = [warning for warning in data.get('warnings', []) if 'ignored' in warning.lower()]
    assert ignored, data.get('warnings')
    assert 'YYYY-MM-DD' in ignored[0]


@pytest.mark.parametrize('bad_date', ['15/01/2024', '1/15/2024'])
def test_upload_route_keeps_saved_employee_when_file_date_unreadable_and_shows_warning(app, bad_date):
    company_id, user_id = _seed_company(app)
    _add_employee(app, company_id)
    client = _client(app, company_id, user_id)

    response = client.post(
        '/payroll',
        data={'file': (BytesIO(_csv('DATE-SAVED', bad_date)), 'synthetic.csv')},
        content_type='multipart/form-data',
    )

    assert response.status_code == 200, response.get_data(as_text=True)[:500]
    body = response.get_data(as_text=True)
    assert 'ignored' in body.lower()
    assert 'YYYY-MM-DD' in body
    with app.app_context():
        run = PayrollRun.query.filter_by(company_id=company_id).one()
        draft = PayrollDraft.query.filter_by(company_id=company_id, payroll_run_id=run.id).one()
        assert [row['id'] for row in draft.employee_data] == ['DATE-SAVED']
        assert Decimal(str(draft.employee_data[0]['basic'])) == Decimal('10000.00')


@pytest.mark.parametrize('bad_date', ['15/01/2024', '1/15/2024'])
def test_new_employee_unreadable_date_stops_upload_and_asks_for_iso_format(app, bad_date):
    company_id, user_id = _seed_company(app)
    client = _client(app, company_id, user_id)

    preview = client.post('/payroll/api/preview', data={'file': (BytesIO(_csv('DATE-NEW', bad_date)), 'synthetic.csv')})
    data = preview.get_json()
    assert preview.status_code == 400
    assert data['ok'] is False
    assert 'YYYY-MM-DD' in data['error']
    assert data['row_errors']

    upload = client.post(
        '/payroll',
        data={'file': (BytesIO(_csv('DATE-NEW', bad_date)), 'synthetic.csv')},
        content_type='multipart/form-data',
        follow_redirects=False,
    )
    assert upload.status_code == 302
    assert 'YYYY-MM-DD' in _flash_text(client)
    with app.app_context():
        assert PayrollRun.query.filter_by(company_id=company_id).count() == 0
