"""Wave 2 of the Stitch layer: the four restyled screens (sign-in, owner
dashboard, employee directory, employee payslip) load the scoped
``stitch2-wave2.css`` layer, that layer stays on ``tokens-2026.css`` colours,
and every id, form name and data hook the screens expose to JS and to the
test suite survives the restyle.

Sibling of ``tests/test_stitch2_screen_layer.py`` (wave 1).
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
CSS = ROOT / 'payroll_engine' / 'static' / 'css' / 'stitch2-wave2.css'

# Template file -> content-area wrapper class added by wave 2.
SCREENS = {
    'auth/login.html': 'signin-screen',
    'dashboard.html': 'dashboard-screen',
    'employees.html': 'directory-screen',
    'employee_portal/payslip_detail.html': 'payslip-view',
}


def _read(relative):
    return (TEMPLATES / relative).read_text(encoding='utf-8')


# ---------------------------------------------------------------------------
# Static design contract
# ---------------------------------------------------------------------------


def test_wave2_layer_uses_tokens_and_no_literal_colours():
    css = CSS.read_text(encoding='utf-8')
    assert ':root' not in css, 'the layer must inherit tokens, not redeclare them'
    assert re.search(r'#[0-9a-fA-F]{3,8}\b', css) is None, 'literal hex colours are not allowed'
    assert re.search(r'\b(?:rgb|hsl)a?\(', css, re.IGNORECASE) is None, 'literal colour functions are not allowed'
    # Same semantic mapping as wave 1: approved green, blocked red, teal for
    # attention, deadlines, net pay and primary action.
    assert '--w2-approved: var(--color-success)' in css
    assert '--w2-blocked: var(--color-danger)' in css
    assert '--w2-teal: var(--brand-primary)' in css


@pytest.mark.parametrize(('template', 'wrapper_class'), SCREENS.items())
def test_every_wave2_screen_loads_both_layers(template, wrapper_class):
    src = _read(template)
    assert 'css/stitch2-2026.css' in src, f'{template} lost the wave-1 layer'
    assert 'css/stitch2-wave2.css' in src, f'{template} does not load the wave-2 layer'
    assert f'stitch2 stitch2-wave2 {wrapper_class}' in src, f'{template} is not scoped by {wrapper_class}'


def test_login_keeps_the_security_critical_fields_and_actions():
    src = _read('auth/login.html')
    for hook in (
        '<form method="POST"',
        'id="loginForm"',
        'id="login_id"',
        'name="login_id"',
        'id="password"',
        'name="password"',
        'id="remember"',
        'name="remember"',
        'id="reviewBtn"',
        'id="identifierHint"',
        'aria-describedby="identifierHint"',
        'autocomplete="username"',
        'maxlength="254"',
        'placeholder="+251 912345678 or name@company.com"',
        'autofocus',
        '<div class="onboarding-actions">',
        'onboarding-btn-create',
        "url_for('auth.register')",
    ):
        assert hook in src, f'login lost {hook!r}'


def test_dashboard_keeps_its_chart_and_metric_hooks():
    src = _read('dashboard.html')
    for hook in (
        'id="payrollBreakdownChart"',
        'id="deductionsChart"',
        'id="chart-payroll-skeleton"',
        'id="chart-payroll-real"',
        'id="chart-deductions-skeleton"',
        'id="chart-deductions-real"',
        'metric-card',
        'first_workspace.html',
    ):
        assert hook in src, f'dashboard lost {hook!r}'


def test_directory_keeps_its_search_filter_and_row_hooks():
    src = _read('employees.html')
    for hook in (
        'id="employee-search"',
        'name="q"',
        'id="employee-department"',
        'name="dept"',
        'data-testid="first-employee-next"',
        'data-deactivate-id',
        'employee-list-name',
        'responsive-card',
        # Money columns sit right, like the reference table's td.num.
        'data-label="Basic Salary" class="text-end"',
        'data-label="Gross" class="text-end"',
    ):
        assert hook in src, f'directory lost {hook!r}'


def test_payslip_keeps_wave1_summary_and_gains_only_a_pdf_frame():
    src = _read('employee_portal/payslip_detail.html')
    for hook in ('stitch2-summary-grid', 'stitch2-summary-card is-net', 'stitch2-net-band'):
        assert hook in src, f'payslip lost the wave-1 hook {hook!r}'
    # The paper-style A4 preview is markup only: no route, no JS, no iframe.
    assert 'w2-pdf-panel' in src
    assert 'payslip-aside' in src
    # Reference arrangement: the 400px slip column comes before the cards.
    assert src.index('payslip-aside') < src.index('payslip-main')
    # The page names the employee, as the reference page head does.
    assert 'Payslip — {{ employee.name }}' in src
    # Issue #148 (the PAYE explanation panel and its drawer) stays out of
    # scope: wave 2 must not add one of its own to this template.
    assert 'How was this calculated' not in src
    assert 'explain-link' not in src
    assert 'drawer' not in src.lower()


def test_confirm_net_pay_figures_are_teal_not_green():
    """Wave-1 nit: net pay on the approval screen uses the teal net-pay
    treatment instead of Bootstrap's green success text."""
    src = _read('payroll_confirm.html')
    assert 'stitch2-net-amount' in src
    assert 'text-success fw-bold">ETB' not in src, 'a net figure is still green'
    assert 'text-success fw-bold fs-5 ms-2' not in src, 'the summary net figure is still green'


def test_payslip_calculation_flow_is_scoped_to_the_payslip():
    """The phone reflow must not reach the shared approval screen."""
    src = _read('employee_portal/payslip_detail.html')
    assert '<div class="w2-payslip-calc">' in src
    assert "{% include '_calculation_flow.html' ignore missing %}" in src
    assert 'w2-payslip-calc' not in _read('payroll_confirm.html')

    css = CSS.read_text(encoding='utf-8')
    assert '@media (max-width: 1024px)' in css
    assert '.payslip-view .w2-payslip-calc .table-responsive' in css
    assert '.payslip-view .w2-payslip-calc .table td' in css
    # responsive.css's 500px table minimum and nowrap cells are overridden
    # only for this block; desktop never enters either media query.
    assert 'min-width: 0;' in css
    assert 'white-space: normal;' in css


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
        company = Company(name='Stitch Wave2 Co', country='ET', currency='ETB')
        db.session.add(company)
        db.session.flush()

        owner = User(email='wave2-owner@example.invalid', phone='0911000001', role='owner', company_id=company.id)
        owner.set_password('Wave2Pass1!')
        employee_user = User(
            email='wave2-employee@example.invalid', phone='0922000001', role='employee', company_id=company.id
        )
        employee_user.set_password('Wave2Pass1!')
        db.session.add_all([owner, employee_user])
        db.session.flush()

        employee = Employee(
            employee_id='WAVE2-1',
            name='Screen Tester',
            basic_salary=Decimal('10000.00'),
            allowances=Decimal('0.00'),
            company_id=company.id,
            user_id=employee_user.id,
        )
        db.session.add(employee)
        db.session.flush()

        run = PayrollRun(company_id=company.id, run_date=date(2026, 11, 1), status='completed')
        db.session.add(run)
        db.session.flush()

        payslip = Payslip(
            payroll_run_id=run.id,
            employee_id=employee.id,
            company_id=company.id,
            gross_salary=Decimal('10000.00'),
            tax=Decimal('1000.00'),
            employee_pension=Decimal('700.00'),
            employer_pension=Decimal('1100.00'),
            net_pay=Decimal('8300.00'),
        )
        db.session.add(payslip)
        db.session.commit()
        ids = {'owner': owner.id, 'employee_user': employee_user.id, 'payslip': payslip.id}
    return ids


def _login_as(client, user_id):
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True


def test_sign_in_renders_the_wave2_layer(app):
    client = app.test_client()
    response = client.get('/auth/login', follow_redirects=True)
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'css/stitch2-wave2.css' in html
    assert 'stitch2 stitch2-wave2 signin-screen' in html
    assert 'name="login_id"' in html


def test_dashboard_renders_the_wave2_layer(app, seeded):
    client = app.test_client()
    _login_as(client, seeded['owner'])
    response = client.get('/')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'css/stitch2-wave2.css' in html
    assert 'stitch2 stitch2-wave2 dashboard-screen' in html


def test_directory_renders_the_wave2_layer(app, seeded):
    client = app.test_client()
    _login_as(client, seeded['owner'])
    response = client.get('/employees')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'css/stitch2-wave2.css' in html
    assert 'stitch2 stitch2-wave2 directory-screen' in html
    assert 'id="employee-search"' in html


def test_payslip_renders_the_wave2_layer_and_pdf_panel(app, seeded):
    # A separate test gets a fresh app context: Flask reuses the pushed test
    # context, so switching identities mid-test would keep the first login.
    client = app.test_client()
    _login_as(client, seeded['employee_user'])
    response = client.get(f'/my/payslips/{seeded["payslip"]}')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert 'css/stitch2-wave2.css' in html
    assert 'stitch2 stitch2-wave2 payslip-view' in html
    assert 'w2-pdf-panel' in html
    assert 'stitch2-net-band' in html


def test_payslip_renders_the_calculation_flow_inside_its_mobile_wrapper(app, seeded):
    client = app.test_client()
    _login_as(client, seeded['employee_user'])
    response = client.get(f'/my/payslips/{seeded["payslip"]}')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    assert '<div class="w2-payslip-calc">' in html
    start = html.index('<div class="w2-payslip-calc">')
    section = html[start : html.index('stitch2-net-band', start)]
    assert 'How this was calculated' in section
    assert 'Gross Salary' in section
    assert 'Taxable Income' in section
    assert 'ETB 10,000.00' in section
