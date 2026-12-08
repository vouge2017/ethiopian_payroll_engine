"""The four-screen Stitch 2 layer: tokens only, wired to every target screen,
and it leaves the ids, form names and frozen figures the app depends on alone.
"""

import os
import re
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

os.environ.setdefault('DB_ENCRYPTION_KEY', 'a-real-encryption-key-32-chars-minimum-here')
os.environ['DATABASE_URL'] = 'sqlite:///:memory:'
os.environ['CELERY_BROKER_URL'] = 'memory://'

from payroll_engine import create_app, db
from payroll_engine.models import Company, Employee, PayrollRun, Payslip, User

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / 'payroll_engine' / 'templates'
CSS = ROOT / 'payroll_engine' / 'static' / 'css' / 'stitch2-2026.css'

SCREENS = {
    'payroll_review_workspace.html': ('stitch2', 'monthly-review'),
    'payroll_confirm.html': ('stitch2', 'monthly-confirm'),
    'payroll_comparison.html': ('stitch2', 'comparison-view'),
    'employee_portal/payslip_detail.html': ('stitch2', 'payslip-view'),
}


def _read(relative):
    return (TEMPLATES / relative).read_text(encoding='utf-8')


# ---------------------------------------------------------------------------
# Static design contract
# ---------------------------------------------------------------------------


def test_screen_layer_uses_tokens_and_no_literal_colours():
    css = CSS.read_text(encoding='utf-8')
    assert ':root' not in css, 'the layer must inherit tokens, not redeclare them'
    assert re.search(r'#[0-9a-fA-F]{3,8}\b', css) is None, 'literal hex colours are not allowed'
    assert re.search(r'\b(?:rgb|hsl)a?\(', css, re.IGNORECASE) is None, 'literal colour functions are not allowed'
    # Semantic mapping: approved is green, blocked is red, attention is teal.
    assert '--stitch2-approved: var(--color-success)' in css
    assert '--stitch2-blocked: var(--color-danger)' in css
    assert '--stitch2-teal: var(--brand-primary)' in css


@pytest.mark.parametrize(('template', 'wrapper_classes'), SCREENS.items())
def test_every_screen_loads_the_layer(template, wrapper_classes):
    src = _read(template)
    assert 'css/stitch2-2026.css' in src
    for css_class in wrapper_classes:
        assert css_class in src


def test_review_workspace_keeps_its_id_and_data_hooks():
    src = _read('payroll_review_workspace.html')
    for hook in (
        'id="monthly-findings"',
        'id="review-employee-tools"',
        'id="review-employee-search"',
        'id="review-employee-count"',
        'id="review-employee-ledger"',
        'id="review-no-match"',
        'id="review-clear-filters"',
        'data-review-employee',
        'data-review-search',
        'data-review-changed',
        'data-review-issues',
        'data-review-filter="all"',
        'data-review-filter="issues"',
        'data-review-filter="changed"',
    ):
        assert hook in src, f'{hook} was removed from the review workspace'


def test_confirm_keeps_every_form_field_the_approval_route_reads():
    src = _read('payroll_confirm.html')
    for hook in (
        'id="approve-form"',
        'id="password"',
        'name="password"',
        'id="totp_code"',
        'name="totp_code"',
        'id="confirm_check"',
        'id="missing_tin_confirmed"',
        'name="missing_tin_confirmed"',
        'name="missing_tin_fingerprint"',
        'id="bankBalance"',
        'id="cashFlowStatus"',
        'id="cashFlowWarning"',
        'id="cashFlowWarningText"',
        'name="run_version"',
        'name="idempotency_key"',
    ):
        assert hook in src, f'{hook} was removed from the confirm screen'


def test_comparison_keeps_selectors_and_canvas_ids():
    src = _read('payroll_comparison.html')
    for hook in ('name="run_a"', 'name="run_b"', 'id="comparisonChart"', 'id="distributionChart"'):
        assert hook in src, f'{hook} was removed from the comparison screen'


# ---------------------------------------------------------------------------
# Rendered proof
# ---------------------------------------------------------------------------


@pytest.fixture
def app():
    app = create_app()
    app.config.update(
        TESTING=True,
        SQLALCHEMY_DATABASE_URI='sqlite:///:memory:',
        WTF_CSRF_ENABLED=False,
        RATELIMIT_ENABLED=False,
    )
    with app.app_context():
        db.create_all()
        from helpers import seed_synthetic_payroll_rule

        seed_synthetic_payroll_rule()
        yield app
        db.session.remove()
        db.drop_all()


@pytest.fixture
def seeded(app):
    with app.app_context():
        company = Company(name='Stitch Screen Co', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()

        owner = User(email='stitch-owner@example.invalid', phone='0911000000', role='owner', company_id=company.id)
        owner.set_password('StitchPass1!')
        employee_user = User(
            email='stitch-employee@example.invalid', phone='0922000000', role='employee', company_id=company.id
        )
        employee_user.set_password('StitchPass1!')
        db.session.add_all([owner, employee_user])
        db.session.flush()

        employee = Employee(
            employee_id='STITCH-1',
            name='Screen Tester',
            basic_salary=Decimal('10000.00'),
            allowances=Decimal('0.00'),
            company_id=company.id,
            user_id=employee_user.id,
        )
        db.session.add(employee)
        db.session.flush()

        older = PayrollRun(company_id=company.id, run_date=date(2026, 10, 1), status='completed')
        newer = PayrollRun(company_id=company.id, run_date=date(2026, 11, 1), status='completed')
        review = PayrollRun(company_id=company.id, run_date=date(2026, 12, 1), status='review')
        db.session.add_all([older, newer, review])
        db.session.flush()

        payslips = []
        for run, gross in ((older, '10000.00'), (newer, '11000.00'), (review, '11000.00')):
            payslip = Payslip(
                payroll_run_id=run.id,
                employee_id=employee.id,
                company_id=company.id,
                gross_salary=Decimal(gross),
                tax=Decimal('1000.00'),
                employee_pension=Decimal('700.00'),
                employer_pension=Decimal('1100.00'),
                net_pay=Decimal(gross) - Decimal('1700.00'),
            )
            db.session.add(payslip)
            payslips.append(payslip)
        db.session.commit()
        ids = {
            'owner': owner.id,
            'employee_user': employee_user.id,
            'review_run': review.id,
            'payslip': payslips[-1].id,
        }
    return ids


def _login_as(client, user_id):
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True


def test_review_and_confirm_render_the_layer(app, seeded):
    client = app.test_client()
    _login_as(client, seeded['owner'])

    review = client.get(f'/payroll/runs/{seeded["review_run"]}/review')
    assert review.status_code == 200
    review_html = review.get_data(as_text=True)
    assert 'css/stitch2-2026.css' in review_html
    assert 'monthly-review stitch2' in review_html
    assert 'stitch2-chip' in review_html

    confirm = client.get(f'/payroll/{seeded["review_run"]}/confirm')
    assert confirm.status_code == 200
    confirm_html = confirm.get_data(as_text=True)
    assert 'css/stitch2-2026.css' in confirm_html
    assert 'id="approve-form"' in confirm_html


def test_comparison_renders_the_layer(app, seeded):
    client = app.test_client()
    _login_as(client, seeded['owner'])

    comparison = client.get('/compare')
    assert comparison.status_code == 200
    comparison_html = comparison.get_data(as_text=True)
    assert 'css/stitch2-2026.css' in comparison_html
    assert 'id="comparisonChart"' in comparison_html
    assert 'id="distributionChart"' in comparison_html
    assert "stitch2Color('--brand-primary')" in comparison_html


def test_payslip_renders_the_layer(app, seeded):
    # A separate test gets a fresh app context: Flask reuses the pushed test
    # context, so switching identities mid-test would keep the first login.
    client = app.test_client()
    _login_as(client, seeded['employee_user'])

    payslip = client.get(f'/my/payslips/{seeded["payslip"]}')
    assert payslip.status_code == 200
    payslip_html = payslip.get_data(as_text=True)
    assert 'css/stitch2-2026.css' in payslip_html
    assert 'stitch2-summary-grid' in payslip_html
    assert 'stitch2-summary-card is-net' in payslip_html
    assert 'stitch2-net-band' in payslip_html
