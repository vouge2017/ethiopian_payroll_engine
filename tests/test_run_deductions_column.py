"""Approved run page: stored deductions make the net pay column add up.

Display-only regression coverage with deliberately fake payslips. No payroll
math, model or migration is involved: the figures below are stored directly on
each Payslip and the page must read them back, flag a gap, and total the rows.
"""

import re
from datetime import UTC, date, datetime
from decimal import Decimal

import pytest

from payroll_engine import create_app, db
from payroll_engine.models import Company, Employee, PayrollRun, Payslip, User

EMPLOYER_PENSION = Decimal('1234.56')  # unmistakably fake; must never reach the table

FAKES = [
    {
        'name': 'No Deductions',
        'employee_id': 'FAKE001',
        'gross': Decimal('10000.00'),
        'tax': Decimal('1650.00'),
        'pension': Decimal('700.00'),
        'unpaid': Decimal('0.00'),
        'sick': Decimal('0.00'),
        'details': None,
        'net': Decimal('7650.00'),
    },
    {
        'name': 'Loan Deduction',
        'employee_id': 'FAKE002',
        'gross': Decimal('10000.00'),
        'tax': Decimal('1650.00'),
        'pension': Decimal('700.00'),
        'unpaid': Decimal('0.00'),
        'sick': Decimal('0.00'),
        'details': [{'type': 'loan', 'label': 'Staff loan', 'amount': 500.00}],
        'net': Decimal('7150.00'),
    },
    {
        'name': 'Leave Penalty',
        'employee_id': 'FAKE003',
        'gross': Decimal('10000.00'),
        'tax': Decimal('1650.00'),
        'pension': Decimal('700.00'),
        'unpaid': Decimal('200.00'),
        'sick': Decimal('0.00'),
        'details': [{'type': 'penalty', 'label': 'Late penalty', 'amount': 50.00}],
        'net': Decimal('7400.00'),
    },
    {
        # 10000 - 1650 - 700 - (75 sick + 500 loan) = 7075, but 7500 was stored.
        'name': 'Broken Row',
        'employee_id': 'FAKE004',
        'gross': Decimal('10000.00'),
        'tax': Decimal('1650.00'),
        'pension': Decimal('700.00'),
        'unpaid': Decimal('0.00'),
        'sick': Decimal('75.00'),
        'details': [{'type': 'loan', 'label': 'Staff loan', 'amount': 500.00}],
        'net': Decimal('7500.00'),
    },
]


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setenv('DATABASE_URL', 'sqlite:///:memory:')
    monkeypatch.setenv('UPLOAD_FOLDER', str(tmp_path))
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
def ctx(app):
    with app.app_context():
        db.session.rollback()
        yield app
        db.session.rollback()
        db.session.remove()


def _seed_run(fakes):
    """Create a company, owner and an approved run holding the given payslips."""
    company = Company(name='DeductionDisplayCo')
    db.session.add(company)
    db.session.commit()
    user = User(phone='09120009999', company_id=company.id, role='owner')
    user.set_password('Test1234!')
    db.session.add(user)
    db.session.commit()

    run = PayrollRun(
        company_id=company.id,
        period='2026-11',
        status='completed',
        run_date=date(2026, 11, 28),
        approved_by=user.id,
        approved_at=datetime.now(UTC),
    )
    db.session.add(run)
    db.session.commit()

    for fake in fakes:
        employee = Employee(
            employee_id=fake['employee_id'],
            name=fake['name'],
            basic_salary=Decimal('10000.00'),
            allowances=Decimal('0.00'),
            company_id=company.id,
            start_date=date(2020, 1, 1),
        )
        db.session.add(employee)
        db.session.flush()
        db.session.add(
            Payslip(
                payroll_run_id=run.id,
                company_id=company.id,
                employee_id=employee.id,
                gross_salary=fake['gross'],
                tax=fake['tax'],
                employee_pension=fake['pension'],
                employer_pension=EMPLOYER_PENSION,
                net_pay=fake['net'],
                sick_leave_reduction=fake['sick'],
                unpaid_leave_reduction=fake['unpaid'],
                deduction_details=fake['details'],
            )
        )
    db.session.commit()
    return company, user, run


def _get_page(app, company, user, run):
    client = app.test_client()
    with client.session_transaction() as session:
        session['_user_id'] = str(user.id)
        session['_fresh'] = True
        session['active_company_id'] = company.id
    page = client.get(f'/payroll/runs/{run.id}')
    assert page.status_code == 200
    return page.get_data(as_text=True)


def _table(html):
    start = html.index('id="payslipTable"')
    return html[start : html.index('</table>', start)]


def _rows(table, css_class):
    return re.findall(rf'<tr class="{css_class}".*?</tr>', table, re.S)


def _money(text, pattern):
    match = re.search(pattern, text, re.S)
    assert match, f'expected money matching {pattern!r}'
    return Decimal(match.group(1).replace(',', ''))


def _cell(row, label):
    return _money(row, rf'data-label="{re.escape(label)}"[^>]*>\s*(?:<strong>)?\s*([\d,]+\.\d{{2}})')


def _total(table, key):
    return _money(table, rf'data-total="{key}"[^>]*>\s*([\d,]+\.\d{{2}})')


def _warning(row):
    match = re.search(r'data-reconciliation-warning[^>]*>\s*Does not add up: difference ([\d,]+\.\d{2})', row, re.S)
    return Decimal(match.group(1).replace(',', '')) if match else None


def test_other_deductions_column_and_row_arithmetic(ctx):
    company, user, run = _seed_run(FAKES)
    html = _get_page(ctx, company, user, run)
    table = _table(html)
    assert 'Other deductions (ETB)' in table

    rows = _rows(table, 'payslip-row')
    assert len(rows) == 4
    for fake, row in zip(FAKES, rows, strict=True):
        assert fake['name'] in row
        other = _cell(row, 'Other deductions')
        expected_other = sum((Decimal(str(value)) for value in (fake['unpaid'], fake['sick'])), Decimal('0.00')) + sum(
            (Decimal(str(item['amount'])) for item in (fake['details'] or [])), Decimal('0.00')
        )
        assert other == expected_other
        gap = _cell(row, 'Gross') - _cell(row, 'Tax') - _cell(row, 'Pension') - other - _cell(row, 'Net Pay')
        if fake['name'] == 'Broken Row':
            assert gap == Decimal('-425.00')
            assert _warning(row) == Decimal('425.00')
        else:
            assert gap == Decimal('0.00')
            assert _warning(row) is None


def test_totals_row_equals_sum_of_rows(ctx):
    company, user, run = _seed_run(FAKES)
    table = _table(_get_page(ctx, company, user, run))
    rows = _rows(table, 'payslip-row')
    for key, label in (
        ('gross', 'Gross'),
        ('tax', 'Tax'),
        ('pension', 'Pension'),
        ('other_deductions', 'Other deductions'),
        ('net', 'Net Pay'),
    ):
        assert _total(table, key) == sum((_cell(row, label) for row in rows), Decimal('0.00'))


def test_calculation_flow_lists_every_stored_deduction(ctx):
    company, user, run = _seed_run(FAKES)
    table = _table(_get_page(ctx, company, user, run))
    flows = _rows(table, 'calc-flow-row')
    assert len(flows) == 4
    assert all('<td colspan="9" class="p-0">' in flow for flow in flows)

    normalized = re.sub(r'\s+', ' ', table)
    assert 'Staff loan: −ETB 500.00' in normalized
    assert 'Late penalty: −ETB 50.00' in normalized
    assert 'Unpaid leave: −ETB 200.00' in normalized
    assert 'Sick leave: −ETB 75.00' in normalized
    assert (
        'Gross 10000.00 - Tax 1650.00 - Employee pension 700.00 - Other deductions 0.00 = Net 7650.00'
    ) in normalized
    assert 'Does not add up: difference 425.00' in normalized


def test_employer_pension_is_not_in_the_table(ctx):
    company, user, run = _seed_run(FAKES)
    html = _get_page(ctx, company, user, run)
    table = _table(html)
    assert 'Employer pension' not in table
    assert '1234.56' not in table
    assert 'Employer cost' in html  # the company-cost card is untouched


def test_malformed_deduction_details_are_flagged(ctx):
    broken = dict(FAKES[0], name='Malformed Details', employee_id='FAKE005', details='not-a-list')
    company, user, run = _seed_run([broken])
    table = _table(_get_page(ctx, company, user, run))
    assert 'Some stored deduction details could not be read' in table
