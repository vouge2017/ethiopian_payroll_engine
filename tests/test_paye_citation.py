"""PAYE citation: Proclamation 979/2016 as amended by Proclamation 1395/2025.

1395/2025 is the Income Tax (Amendment) Proclamation. It amends 979/2016 and
does not replace it, so every user-visible law-naming text uses the combined
phrase and keeps the original article numbers (Arts 10, 12, 88; Art. 12(1)(c)).
1395/2025 alone is allowed only for the new brackets or rates. Text only: no
tax, pension or rounding logic is involved.
"""

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from payroll_engine import constants

ROOT = Path(__file__).resolve().parents[1]
PRINCIPAL = '979/2016'
AMENDMENT = '1395/2025'
COMBINED = 'Income Tax Proclamation No. 979/2016, as amended by Proclamation No. 1395/2025'
WRONG_FULL_NAME = 'Income Tax Proclamation No. 1395/2025'
WRONG_SHORT_NAME = 'Income Tax Proc. 1395/2025'
AMENDED_PHRASE = 'Proc. 979/2016 Arts 10, 12, 88 as amended by 1395/2025'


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
    payslip = Payslip(payroll_run_id=locked_run.id, company_id=company.id, employee_id=employee.id, **values)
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


def test_pension_notice_uses_combined_phrase():
    text = constants.PENDING_PAYE_NOTICE_TEXT
    assert COMBINED in text
    assert 'RC-38000-01' in text
    assert WRONG_FULL_NAME not in text


def test_approve_page_shows_combined_phrase(app, pages, monkeypatch):
    _enable_notice(monkeypatch)

    client = app.test_client()
    _login(client, pages['owner_id'], pages['company_id'])

    confirm = client.get(f'/payroll/{pages["review_run_id"]}/confirm')
    assert confirm.status_code == 200
    confirm_html = confirm.get_data(as_text=True)
    assert COMBINED in confirm_html
    assert WRONG_FULL_NAME not in confirm_html


def test_results_page_shows_combined_phrase(app, pages, monkeypatch):
    _enable_notice(monkeypatch)

    client = app.test_client()
    _login(client, pages['owner_id'], pages['company_id'])

    results = client.get(f'/payroll/runs/{pages["locked_run_id"]}')
    assert results.status_code == 200
    results_html = results.get_data(as_text=True)
    assert COMBINED in results_html
    assert WRONG_FULL_NAME not in results_html


def test_portal_payslip_shows_combined_phrase(app, pages, monkeypatch):
    _enable_notice(monkeypatch)

    portal = app.test_client()
    _login(portal, pages['employee_user_id'], pages['company_id'])
    payslip_page = portal.get(f'/my/payslips/{pages["payslip_id"]}')
    assert payslip_page.status_code == 200
    payslip_html = payslip_page.get_data(as_text=True)
    assert COMBINED in payslip_html
    assert WRONG_FULL_NAME not in payslip_html


def test_payslip_pdf_footer_shows_combined_phrase(app, monkeypatch, tmp_path):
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
    assert 'Proclamation No. 979/2016' in text
    assert 'as amended by Proclamation No. 1395/2025' in text
    assert WRONG_FULL_NAME not in text


def test_settlement_tax_method_note_keeps_articles_and_amendment():
    from payroll_engine.services.settlement_service import TAX_METHOD_NOTE

    assert AMENDED_PHRASE in TAX_METHOD_NOTE
    assert 'Arts 10, 12, 88' in TAX_METHOD_NOTE


def test_settlement_detail_keeps_article_and_amendment():
    text = (ROOT / 'payroll_engine' / 'templates' / 'settlement_detail.html').read_text(encoding='utf-8')
    assert 'Income Tax Proc. 979/2016 Art. 12(1)(c) as amended by 1395/2025; rates per Proc. 1395/2025' in text


def _scanned_files():
    template_dir = ROOT / 'payroll_engine' / 'templates'
    files = sorted(template_dir.rglob('*.html'))
    files += [
        ROOT / 'payroll_engine' / name
        for name in (
            'help_bp.py',
            'verification_bp.py',
            'constants.py',
            'i18n.py',
            'i18n_om.py',
            'services/settlement_service.py',
        )
    ]
    return files


def test_no_amendment_alone_full_name_remains():
    """1395/2025 may appear alone only for brackets/rates, never as the full law name."""
    leftovers = []
    for path in _scanned_files():
        for lineno, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if WRONG_FULL_NAME in line or WRONG_SHORT_NAME in line:
                leftovers.append(f'{path.relative_to(ROOT)}:{lineno}: {line.strip()}')
    assert not leftovers, 'Amendment cited as the law on its own:\n' + '\n'.join(leftovers)


def test_every_as_amended_phrase_names_principal_law():
    missing = []
    for path in _scanned_files():
        for lineno, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if 'as amended by' not in line:
                continue
            if PRINCIPAL not in line:
                missing.append(f'{path.relative_to(ROOT)}:{lineno}: {line.strip()}')
    assert not missing, '"as amended" without 979/2016:\n' + '\n'.join(missing)


def test_bracket_tooltips_name_the_amendment():
    """Bracket tooltips must attribute the schedule to 1395/2025 or the combined phrase."""
    missing = []
    for path in _scanned_files():
        for lineno, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
            if 'Brackets:' not in line and 'Bracket rates:' not in line:
                continue
            if AMENDMENT not in line:
                missing.append(f'{path.relative_to(ROOT)}:{lineno}: {line.strip()}')
    assert not missing, 'Bracket text without 1395/2025:\n' + '\n'.join(missing)
