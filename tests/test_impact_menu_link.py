"""Regression test for issue #128.

The Impact Calculator sidebar link must be visible to every company,
including companies with 20 or fewer employees.
"""

import os
import re
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'

from payroll_engine import create_app, db
from payroll_engine.models import Company, Employee, User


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


def _setup_impact_test(app, num_employees=2):
    """Create a company with an owner and ``num_employees`` employees."""
    with app.app_context():
        company = Company(name='ImpactMenuTestCo')
        db.session.add(company)
        db.session.flush()

        owner = User(phone='0911000128', role='owner', company_id=company.id)
        owner.set_password('OwnerPass1!')
        db.session.add(owner)
        db.session.flush()

        for i in range(num_employees):
            db.session.add(
                Employee(
                    employee_id=f'IMP{i + 1:03d}',
                    name=f'Impact Employee {i + 1}',
                    basic_salary=5000 + i * 1000,
                    company_id=company.id,
                )
            )

        db.session.commit()
        return company.id, owner.id


def test_impact_calculator_link_visible_for_two_employee_company(app):
    """A 2-employee company still gets the Impact Calculator sidebar link."""
    _setup_impact_test(app, num_employees=2)
    client = app.test_client()
    client.post('/auth/login', data={'login_id': '0911000128', 'password': 'OwnerPass1!'})

    resp = client.get('/')

    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    assert re.search(
        r'<a[^>]*href="/impact"[^>]*>.*?Impact Calculator.*?</a>',
        html,
        re.DOTALL,
    ), 'Impact Calculator sidebar link is missing for a 2-employee company'
