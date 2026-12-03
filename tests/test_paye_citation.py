"""The PAYE legal citation shown to users is Income Tax Proclamation 1395/2025.

The old text cited 979/2016 on the approve screen, the approved-run screen,
the employee-portal payslip, the payslip PDF footer and several help/verification
strings. This is text only: no tax, pension or rounding logic is involved.
"""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payroll_engine import constants

ROOT = Path(__file__).resolve().parents[1]
OLD = '979/2016'
NEW = '1395/2025'


@pytest.fixture
def app():
    from payroll_engine import create_app, db

    flask_app = create_app()
    flask_app.config['TESTING'] = True
    flask_app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///:memory:'
    flask_app.config['WTF_CSRF_ENABLED'] = False
    with flask_app.app_context():
        db.create_all()
        from helpers import seed_synthetic_payroll_rule

        seed_synthetic_payroll_rule()
        yield flask_app
        db.session.remove()


@pytest.fixture
def pages(app):
    """One locked run + payslip plus an owner and the linked employee user."""
    from payroll_engine import db
    from payroll_engine.models import Company, Employee, PayrollRun, Payslip, User

    company = Company(name='Citation Co')
    db.session.add(company)
    db.session.flush()
    owner = User(phone='0910000201', role='owner', company_id=company.id)
    owner.set_password('Test1234!')
    employee_user = User(phone='0911000202', role='employee', company_id=company.id)
    employee_user.set_password('Test1234!')
    db.session.add_all([owner, employee_user])
    db.session.flush()
    employee = Employee(
        employee_id='CIT001',
        name='Citation Example',
        phone='0911000202',
        basic_salary=Decimal('10000'),
        allowances=Decimal('0'),
        company_id=company.id,
        user_id=employee_user.id,
    )
    db.session.add(employee)
    db.session.flush()

    values = {
        'gross_salary': Decimal('10000.00'),
        'taxable_income': Decimal('10000.00'),
        'exempt_allowances': Decimal('0.00'),
        'tax': Decimal('1650.00'),
        'employee_pension': Decimal('700.00'),
        'employer_pension': Decimal('1100.00'),
        'net_pay': Decimal('7650.00'),
    }
    locked_run = PayrollRun(company_id=company.id, run_date=date(2026, 9, 1), status='locked')
    locked_run.generate_period()
    db.session.add(locked_run)
    db.session.flush()
    locked_run.generate_reference()
    payslip = Payslip(
        payroll_run_id=locked_run.id, company_id=company.id, employee_id=employee.id, **values
    )
    db.session.add(payslip)

    review_run = PayrollRun(company_id=company.id, run_date=date(2026, 10, 1), status='review')
    db.session.add(review_run)
    db.session.commit()
    return {
        'company_id': company.id,
        'owner_id': owner.id,
        'employee_user_id': employee_user.id,
        'locked_run_id': locked_run.id,
        'review_run_id': review_run.id,
        'payslip_id': payslip.id,
    }


def _login(client, user_id, company_id):
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id


def _enable_notice(monkeypatch):
    monkeypatch.delenv('PAYROLL_PENDING_TAX_NOTICE', raising=False)
    monkeypatch.setattr(constants, 'PENDING_CONFIRMATION_NOTICE', True)


def test_notice_constant_cites_1395_2025():
    text = constants.PENDING_PAYE_NOTICE_TEXT
    assert 'Proclamation No. 1395/2025' in text
    assert OLD not in text
    assert 'RC-38000-01' in text


def test_approve_page_shows_new_citation(app, pages, monkeypatch):
    _enable_notice(monkeypatch)

    client = app.test_client()
    _login(client, pages['owner_id'], pages['company_id'])

    confirm = client.get(f'/payroll/{pages["review_run_id"]}/confirm')
    assert confirm.status_code == 200
    confirm_html = confirm.get_data(as_text=True)
    assert NEW in confirm_html
    assert OLD not in confirm_html


def test_results_page_shows_new_citation(app, pages, monkeypatch):
    _enable_notice(monkeypatch)

    client = app.test_client()
    _login(client, pages['owner_id'], pages['company_id'])

    results = client.get(f'/payroll/runs/{pages["locked_run_id"]}')
    assert results.status_code == 200
    results_html = results.get_data(as_text=True)
    assert NEW in results_html
    assert OLD not in results_html


def test_portal_payslip_shows_new_citation(app, pages, monkeypatch):
    _enable_notice(monkeypatch)

    portal = app.test_client()
    portal.post('/auth/login', data={'login_id': '0911000202', 'password': 'Test1234!'})
    payslip_page = portal.get(f'/my/payslips/{pages["payslip_id"]}')
    assert payslip_page.status_code == 200
    payslip_html = payslip_page.get_data(as_text=True)
    assert NEW in payslip_html
    assert OLD not in payslip_html


def test_payslip_pdf_footer_shows_new_citation(app, monkeypatch, tmp_path):
    _enable_notice(monkeypatch)

    from pypdf import PdfReader

    from payroll_engine.pdf import generate_payslip

    emp = {
        'id': 'CITPDF',
        'name': 'Citation Pdf',
        'basic': Decimal('10000.00'),
        'allowances': Decimal('0.00'),
        'gross': Decimal('10000.00'),
        'tax': Decimal('1650.00'),
        'pension_employee': Decimal('700.00'),
        'pension_employer': Decimal('1100.00'),
        'net': Decimal('7650.00'),
        'period': 'September 2026',
        'department': '',
        'position': '',
        'bank': '',
        'tax_explanation': '',
    }
    path = generate_payslip(emp, output_dir=str(tmp_path), company={'name': 'Citation Co', 'address': ''})
    reader = PdfReader(path)
    raw_text = '\n'.join((page.extract_text() or '') for page in reader.pages)
    text = ' '.join(raw_text.split())
    assert 'Proclamation No. 1395/2025' in text
    assert OLD not in text


def _scanned_files():
    template_dir = ROOT / 'payroll_engine' / 'templates'
    files = sorted(template_dir.rglob('*.html'))
    files += [
        ROOT / 'payroll_engine' / name
        for name in ('help_bp.py', 'verification_bp.py', 'constants.py', 'i18n.py', 'i18n_om.py')
    ]
    return files


def test_no_user_visible_old_citation_remains():
    """Guard: only the GROUP C source comments may still mention 979/2016."""
    leftovers = []
    for path in _scanned_files():
        for lineno, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if OLD not in line:
                continue
            if line.lstrip().startswith('#'):
                continue
            leftovers.append(f'{path.relative_to(ROOT)}:{lineno}: {line.strip()}')
    assert not leftovers, 'User-visible 979/2016 citation remains:\n' + '\n'.join(leftovers)
