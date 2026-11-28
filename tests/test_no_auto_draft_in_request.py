"""The request hook must not create draft payroll runs (issue #103)."""

import os
import sys
from datetime import date
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from helpers import seed_synthetic_payroll_rule
from helpers_synthetic_month import complete_month, make_app

from payroll_engine import db
from payroll_engine.models import Company, Employee, PayrollRun, User, UserCompany

FIXED_DAY = date(2026, 11, 28)
PASSWORD = 'Test1234!'


class FixedDate(date):
    @classmethod
    def today(cls):
        return FIXED_DAY


@pytest.fixture
def app(monkeypatch, tmp_path):
    import config

    monkeypatch.setenv('FLASK_ENV', 'testing')
    monkeypatch.setattr(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
    app = make_app('sqlite:///:memory:', tmp_path)
    yield app
    with app.app_context():
        db.session.remove()
        db.engine.dispose()


def _seed_company(app):
    with app.app_context():
        seed_synthetic_payroll_rule()
        company = Company(name='Hook Guard QA PLC', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()
        owner = User(company_id=company.id, phone='0912000103', role='owner')
        owner.set_password(PASSWORD)
        db.session.add(owner)
        db.session.flush()
        db.session.add(UserCompany(user_id=owner.id, company_id=company.id, role='owner'))
        db.session.add_all(
            [
                Employee(
                    company_id=company.id,
                    employee_id='HOOK001',
                    name='Invented Hook Employee One',
                    basic_salary=10000,
                    allowances=1000,
                ),
                Employee(
                    company_id=company.id,
                    employee_id='HOOK002',
                    name='Invented Hook Employee Two',
                    basic_salary=8000,
                    allowances=500,
                ),
            ]
        )
        db.session.commit()
        return company.id, owner.phone


def test_logged_in_request_does_not_create_a_draft_run(app):
    company_id, phone = _seed_company(app)
    client = app.test_client()

    with patch('payroll_engine.date', FixedDate):
        login = client.post('/auth/login', data={'login_id': phone, 'password': PASSWORD})
        assert login.status_code == 302
        response = client.get('/payroll/spreadsheet')
        assert response.status_code == 200

        with app.app_context():
            assert PayrollRun.query.filter_by(company_id=company_id).count() == 0


def test_synthetic_month_completes_with_hook_date_at_month_end(app):
    with patch('payroll_engine.date', FixedDate):
        complete_month(app)
