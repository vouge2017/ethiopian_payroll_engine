"""Diff check routes: login gate, CSRF protection, safe column mapping and
no raw exception text in the 500 page.
"""

import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
os.environ.setdefault('CELERY_BROKER_URL', 'memory://')

import pytest

from payroll_engine import db
from payroll_engine.models import Company, User


@pytest.fixture
def app():
    from payroll_engine import create_app

    app = create_app()
    app.config['TESTING'] = True
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    app.config['WTF_CSRF_ENABLED'] = True
    with app.app_context():
        db.create_all()
        company = Company(name='Diff Co')
        db.session.add(company)
        db.session.flush()
        user = User(email='owner@diff.test', role='owner', company_id=company.id)
        user.set_password('TestPass1!')
        db.session.add(user)
        db.session.commit()
        app.config['DIFF_TEST_USER_ID'] = user.id
        yield app
        db.session.remove()
        db.drop_all()


def _login(app):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess['_user_id'] = str(app.config['DIFF_TEST_USER_ID'])
        sess['_fresh'] = True
    return client


def _csv():
    return io.BytesIO(b'employee_id,name,basic_salary,allowances\nEMP1,Test,10000,0\n')


def test_diff_upload_page_requires_login(app):
    anonymous = app.test_client()
    resp = anonymous.get('/diff/', follow_redirects=False)
    assert resp.status_code == 302
    assert '/auth/login' in resp.headers['Location']


def test_diff_compare_rejects_missing_csrf_token(app):
    client = _login(app)
    app.config['WTF_CSRF_ENABLED'] = True
    resp = client.post(
        '/diff/compare',
        data={'file': (_csv(), 'synthetic.csv')},
        content_type='multipart/form-data',
        follow_redirects=False,
    )
    # CSRF rejection never reaches comparison code: no result is cached.
    assert resp.status_code in (302, 400)
    assert not getattr(app, 'diff_results', {})


def test_diff_compare_malformed_column_key_is_400_not_500(app):
    app.config['WTF_CSRF_ENABLED'] = False
    client = _login(app)
    resp = client.post(
        '/diff/compare',
        data={'file': (_csv(), 'synthetic.csv'), 'col_notanumber': 'basic_salary'},
        content_type='multipart/form-data',
    )
    assert resp.status_code == 400
    assert b'Invalid column mapping' in resp.data


def test_diff_compare_500_does_not_echo_exception_text(app, monkeypatch):
    app.config['WTF_CSRF_ENABLED'] = False
    client = _login(app)

    def boom(*args, **kwargs):
        raise RuntimeError('secret-internal-detail-postgres://user:pw@host')

    monkeypatch.setattr('payroll_engine.diff_check.compare_spreadsheet', boom)
    resp = client.post(
        '/diff/compare',
        data={'file': (_csv(), 'synthetic.csv')},
        content_type='multipart/form-data',
    )
    assert resp.status_code == 500
    assert b'secret-internal-detail' not in resp.data
    assert b'Diff check failed' in resp.data
