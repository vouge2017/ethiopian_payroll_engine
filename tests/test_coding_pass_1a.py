"""Focused regressions for Coding Pass 1A.

1. Idempotent baseline 2025-v1 TaxRule seeding: helper, CLI, fresh schema
   initialization via create_app and the Alembic data migration.
2. Historical CSV import must not overwrite a completed (or locked) run.
3. Formula-injection escaping (including leading CR) on previously unguarded
   CSV/XLSX exports, including titles and all text cells.
"""

import csv
import importlib.util
import io
import json
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest
import sqlalchemy as sa

import config
from payroll_engine import create_app, db
from payroll_engine.models import Company, Employee, PayrollRun, Payslip, TaxRule, User


@pytest.fixture
def app(monkeypatch, tmp_path):
    monkeypatch.setattr(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI', 'sqlite:///:memory:')
    monkeypatch.setenv('UPLOAD_FOLDER', str(tmp_path / 'uploads'))
    app = create_app()
    app.config.update(TESTING=True, WTF_CSRF_ENABLED=False, UPLOAD_FOLDER=str(tmp_path / 'uploads'))
    with app.app_context():
        db.create_all()
        assert TaxRule.query.count() == 0
        yield app
        db.session.remove()
        db.drop_all()


def _login(client, user_id, company_id):
    with client.session_transaction() as session:
        session['_user_id'] = str(user_id)
        session['_fresh'] = True
        session['active_company_id'] = company_id


# ---------------------------------------------------------------------------
# Fix 1: idempotent TaxRule seeding
# ---------------------------------------------------------------------------


def test_cli_and_helper_seed_tax_rules_idempotently(app):
    from payroll_engine.tax_rules_seed import RULES_NOTES, seed_tax_rules
    from seed_tax_rules import RULES_2025

    assert TaxRule.query.count() == 0
    runner = app.test_cli_runner()
    first = runner.invoke(args=['seed-tax-rules'])
    assert first.exit_code == 0, first.output
    assert 'Seeded tax rule: 2025-v1' in first.output
    assert TaxRule.query.count() == 1
    row = TaxRule.query.one()
    assert row.version_name == '2025-v1'
    assert row.effective_date == date(2025, 7, 7)
    assert row.country == 'ET'
    assert row.status == 'active'
    assert row.notes == RULES_NOTES
    assert row.rules_json == RULES_2025

    second = runner.invoke(args=['seed-tax-rules'])
    assert second.exit_code == 0, second.output
    assert 'already exists' in second.output
    assert TaxRule.query.count() == 1

    existing, created = seed_tax_rules()
    assert existing.id == row.id and created is False
    assert TaxRule.query.count() == 1

    db.session.delete(row)
    db.session.commit()
    fresh, created = seed_tax_rules()
    assert created is True and fresh.version_name == '2025-v1'
    assert seed_tax_rules()[1] is False
    assert TaxRule.query.count() == 1


def test_create_app_seeds_rule_when_schema_already_exists(tmp_path, monkeypatch):
    db_path = tmp_path / 'fresh_seed.db'
    uri = f'sqlite:///{db_path.as_posix()}'
    monkeypatch.setattr(config.TestingConfig, 'SQLALCHEMY_DATABASE_URI', uri)
    monkeypatch.setenv('UPLOAD_FOLDER', str(tmp_path / 'uploads'))

    first = create_app()
    first.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    with first.app_context():
        db.create_all()
        # create_app ran before create_all, so it must not have seeded yet.
        assert TaxRule.query.count() == 0
        db.session.remove()
        db.engine.dispose()

    second = create_app()
    second.config.update(TESTING=True, WTF_CSRF_ENABLED=False)
    with second.app_context():
        rows = TaxRule.query.filter_by(version_name='2025-v1').all()
        assert len(rows) == 1
        assert rows[0].status == 'active'
        db.session.remove()
        db.engine.dispose()


def test_seed_migration_inserts_once_and_matches_seed_values(monkeypatch):
    from payroll_engine import tax_rules_seed

    canonical = tax_rules_seed.RULES_2025

    path = Path(__file__).resolve().parents[1] / 'migrations' / 'versions' / 'n20261222a01_seed_2025_tax_rule.py'
    spec = importlib.util.spec_from_file_location('seed_2025_tax_rule_migration', path)
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)
    assert migration.down_revision == 'm20261214a01'
    assert canonical == migration.RULES_2025

    engine = sa.create_engine('sqlite:///:memory:')
    TaxRule.__table__.create(engine)
    with engine.begin() as conn:
        monkeypatch.setattr(migration.op, 'get_bind', lambda: conn)
        migration.upgrade()
        migration.upgrade()
    migration.downgrade()

    with engine.connect() as conn:
        rows = conn.execute(
            sa.text('SELECT version_name, effective_date, country, status, notes, rules_json FROM tax_rule ORDER BY id')
        ).all()
    assert len(rows) == 1
    version, effective, country, status, notes, rules_json = rows[0]
    assert version == '2025-v1'
    assert effective == '2025-07-07'
    assert country == 'ET'
    assert status == 'active'
    assert notes == migration.RULES_NOTES
    stored_rules = json.loads(rules_json) if isinstance(rules_json, str) else rules_json
    assert stored_rules == canonical


# ---------------------------------------------------------------------------
# Fix 2: completed/locked historical runs cannot be overwritten by CSV import
# ---------------------------------------------------------------------------


def _seed_import_case(app, *, status, source='import'):
    company = Company(name='Synthetic Import Co')
    db.session.add(company)
    db.session.flush()
    user = User(company_id=company.id, role='owner', phone='0910000999', email='owner@synthetic.invalid')
    user.set_password('Synthetic1!')
    employee = Employee(
        company_id=company.id,
        employee_id='SYN001',
        name='Synthetic Worker',
        basic_salary=Decimal('10000.00'),
        allowances=Decimal('0'),
    )
    db.session.add_all([user, employee])
    db.session.flush()
    run = PayrollRun(
        company_id=company.id,
        run_date=date(2026, 9, 1),
        period='2026-09',
        status=status,
        source=source,
        reference=f'HIST-{status}',
    )
    db.session.add(run)
    db.session.flush()
    payslip = Payslip(
        company_id=company.id,
        payroll_run_id=run.id,
        employee_id=employee.id,
        gross_salary=Decimal('10000.00'),
        tax=Decimal('900.00'),
        employee_pension=Decimal('700.00'),
        employer_pension=Decimal('1100.00'),
        net_pay=Decimal('8400.00'),
    )
    db.session.add(payslip)
    db.session.commit()
    client = app.test_client()
    _login(client, user.id, company.id)
    return company, run, payslip, client


@pytest.mark.parametrize('status', ['completed', 'locked'])
@pytest.mark.parametrize('source', ['import', 'upload'])
def test_historical_import_rejects_existing_completed_or_locked_run(app, status, source):
    company, run, payslip, client = _seed_import_case(app, status=status, source=source)
    csv_bytes = (
        b'employee_id,month,year,basic_salary,gross,tax,pension,net\nSYN001,9,2026,10000,99999.00,1.00,700.00,1.00\n'
    )
    response = client.post(
        '/payroll/import',
        data={'file': (io.BytesIO(csv_bytes), 'synthetic.csv')},
        follow_redirects=True,
    )
    assert response.status_code == 200
    body = response.get_data(as_text=True).lower()
    assert '2026-09' in body
    assert 'completed' in body or 'locked' in body
    assert 'overwritten' in body

    db.session.expire_all()
    stored_run = db.session.get(PayrollRun, run.id)
    stored_payslip = db.session.get(Payslip, payslip.id)
    assert stored_run.status == status
    assert stored_payslip.gross_salary == Decimal('10000.00')
    assert stored_payslip.tax == Decimal('900.00')
    assert stored_payslip.net_pay == Decimal('8400.00')
    assert PayrollRun.query.filter_by(company_id=company.id, period='2026-09').count() == 1
    assert Payslip.query.filter_by(company_id=company.id, payroll_run_id=run.id).count() == 1


# ---------------------------------------------------------------------------
# Fix 3: complete CSV/XLSX formula-injection escaping
# ---------------------------------------------------------------------------


def _seed_export_case(app):
    company = Company(name='=CMD_COMPANY')
    db.session.add(company)
    db.session.flush()
    user = User(company_id=company.id, role='owner', phone='0910000998', email='=OWNER@example.invalid')
    user.set_password('Synthetic1!')
    employee = Employee(
        company_id=company.id,
        employee_id='@EMP',
        name='=CMD_NAME',
        phone='+PHONE',
        department='-DEPT',
        position='\r=POS',
        basic_salary=Decimal('10000.00'),
        allowances=Decimal('500.00'),
        bank_or_telebirr='+BANK',
        tin='-TIN',
        employee_type='=TYPE',
        start_date=date(2025, 1, 1),
        fayda_fin='@FIN',
    )
    db.session.add_all([user, employee])
    db.session.flush()
    run = PayrollRun(
        company_id=company.id,
        run_date=date(2026, 9, 1),
        period='+PERIOD',
        status='completed',
        source='upload',
        reference='=RUN_REF',
        approved_by=user.id,
        approved_at=datetime(2026, 9, 2, 12, 0, tzinfo=UTC),
    )
    db.session.add(run)
    db.session.flush()
    payslip = Payslip(
        company_id=company.id,
        payroll_run_id=run.id,
        employee_id=employee.id,
        gross_salary=Decimal('10500.00'),
        tax=Decimal('1000.00'),
        employee_pension=Decimal('700.00'),
        employer_pension=Decimal('1100.00'),
        net_pay=Decimal('8800.00'),
        payslip_type='=TYPE',
    )
    db.session.add(payslip)
    db.session.commit()
    return company, user, employee, run, payslip


def _xlsx_values(data):
    workbook = openpyxl.load_workbook(io.BytesIO(data))
    return [
        cell.value
        for sheet in workbook.worksheets
        for row in sheet.iter_rows()
        for cell in row
        if cell.value is not None
    ]


def test_erca_and_pension_xlsx_and_csv_escape_all_text_cells(app):
    company, _user, _employee, _run, payslip = _seed_export_case(app)
    from payroll_engine.reports import (
        _generate_erca_csv,
        _generate_pension_csv,
        _generate_yearly_csv,
        generate_erca_report,
        generate_pension_report,
        generate_yearly_summary,
    )

    # Custom ERCA template exercises title, name, id, department and static TIN.
    company.report_templates = {
        'erca': {
            'columns': [
                {'key': 'row_number', 'label': 'No.', 'data_path': '_row_number', 'enabled': True, 'order': 0},
                {'key': 'employee_name', 'label': 'Name', 'data_path': 'employee.name', 'enabled': True, 'order': 1},
                {
                    'key': 'employee_id',
                    'label': 'Employee ID',
                    'data_path': 'employee.employee_id',
                    'enabled': True,
                    'order': 2,
                },
                {
                    'key': 'department',
                    'label': 'Department',
                    'data_path': 'employee.department',
                    'enabled': True,
                    'order': 3,
                },
                {'key': 'tin', 'label': '=TIN_HEADER', 'static_value': '-TIN', 'enabled': True, 'order': 4},
                {'key': 'net_pay', 'label': 'Net Pay', 'data_path': 'net', 'enabled': True, 'order': 5},
            ]
        }
    }
    db.session.commit()

    erca_xlsx = _xlsx_values(generate_erca_report([payslip], '=CMD_COMPANY', '=PERIOD', company=company))
    assert '\t=CMD_COMPANY' in erca_xlsx
    assert '\t=CMD_NAME' in erca_xlsx
    assert '\t@EMP' in erca_xlsx
    assert '\t-DEPT' in erca_xlsx
    assert '\t-TIN' in erca_xlsx
    assert '\t=TIN_HEADER' in erca_xlsx

    erca_csv = list(csv.reader(io.StringIO(_generate_erca_csv([payslip], '=CMD_COMPANY', '=PERIOD').decode())))
    assert erca_csv[0][1] == '\t=CMD_COMPANY'
    assert erca_csv[0][2] == '\t=PERIOD'
    assert '\t=CMD_NAME' in erca_csv[2]

    pension_xlsx = _xlsx_values(generate_pension_report([payslip], '=PENSION_CO', '=PERIOD'))
    assert '\t=PENSION_CO' in pension_xlsx
    assert '\t@EMP' in pension_xlsx
    assert '\t=CMD_NAME' in pension_xlsx

    pension_csv = list(csv.reader(io.StringIO(_generate_pension_csv([payslip], '=PENSION_CO', '=PERIOD').decode())))
    assert pension_csv[0][1] == '\t=PENSION_CO'
    assert pension_csv[0][2] == '\t=PERIOD'
    assert pension_csv[2][1] == '\t@EMP'
    assert pension_csv[2][2] == '\t=CMD_NAME'

    yearly_xlsx = _xlsx_values(generate_yearly_summary([payslip], '=YEAR_CO', 2026))
    assert '\t=YEAR_CO' in yearly_xlsx
    assert '\t@EMP' in yearly_xlsx
    assert '\t=CMD_NAME' in yearly_xlsx

    yearly_csv = list(csv.reader(io.StringIO(_generate_yearly_csv([payslip], '=YEAR_CO', 2026).decode())))
    assert yearly_csv[0][1] == '\t=YEAR_CO'
    assert yearly_csv[2][1] == '\t@EMP'
    assert yearly_csv[2][2] == '\t=CMD_NAME'


def test_http_csv_exports_escape_formula_prefixes(app):
    company, user, *_ = _seed_export_case(app)
    client = app.test_client()
    _login(client, user.id, company.id)

    emp_resp = client.get('/employees/export')
    assert emp_resp.status_code == 200
    emp_rows = list(csv.reader(io.StringIO(emp_resp.get_data(as_text=True))))
    emp_row = next(row for row in emp_rows[1:] if row)
    assert emp_row[0] == '\t@EMP'
    assert emp_row[1] == '\t=CMD_NAME'
    assert emp_row[2] == '\t+PHONE'
    assert emp_row[3] == '\t-DEPT'
    assert emp_row[4] == '\t\r=POS'
    assert emp_row[8] == '\t=TYPE'
    assert emp_row[9] == '\t+BANK'
    assert emp_row[10] == '\t-TIN'

    history_resp = client.get('/payroll/export')
    assert history_resp.status_code == 200
    history_rows = list(csv.reader(io.StringIO(history_resp.get_data(as_text=True))))
    history_row = next(row for row in history_rows[1:] if row)
    assert history_row[0] == '\t=RUN_REF'
    assert history_row[1] == '\t+PERIOD'
    assert history_row[-1] == '\t=OWNER@example.invalid'

    payslip_resp = client.get('/payroll/payslips/export')
    assert payslip_resp.status_code == 200
    payslip_rows = list(csv.reader(io.StringIO(payslip_resp.get_data(as_text=True))))
    payslip_row = next(row for row in payslip_rows[1:] if row)
    assert payslip_row[0] == '\t+PERIOD'
    assert payslip_row[1] == '\t=RUN_REF'
    assert payslip_row[2] == '\t@EMP'
    assert payslip_row[3] == '\t=CMD_NAME'
    assert payslip_row[4] == '\t-DEPT'
    assert payslip_row[13] == '\t+BANK'
    assert payslip_row[14] == '\t=TYPE'


def _malicious_journal():
    return {
        'date': '=DATE',
        'reference': '=REF',
        'period': '+PERIOD',
        'company': '@COMPANY',
        'journal_lines': [
            {
                'account': '=5100',
                'name': '=Salary Expense',
                'debit': Decimal('100.00'),
                'credit': Decimal('0'),
                'type': 'expense',
            },
            {
                'account': '2100',
                'name': '@PAYE',
                'debit': Decimal('0'),
                'credit': Decimal('100.00'),
                'type': 'liability',
            },
        ],
        'entries': [
            {
                'employee_id': '=EMP',
                'employee_name': '=NAME',
                'department': '@DEPT',
                'gross': Decimal('100.00'),
                'tax': Decimal('10.00'),
                'pension_employee': Decimal('7.00'),
                'pension_employer': Decimal('11.00'),
                'net_pay': Decimal('82.00'),
            }
        ],
        'totals': {
            'gross': Decimal('100.00'),
            'tax': Decimal('10.00'),
            'pension_employee': Decimal('7.00'),
            'pension_employer': Decimal('11.00'),
            'net': Decimal('82.00'),
        },
    }


def test_accounting_csv_exports_escape_and_iif_structure_is_preserved():
    from payroll_engine.accounting_bp import (
        _export_generic_csv,
        _export_peachtree,
        _export_quickbooks_iif,
        _export_xero,
    )

    journal = _malicious_journal()

    def _flat(response):
        rows = list(csv.reader(io.StringIO(response.get_data(as_text=True))))
        return [cell for row in rows for cell in row]

    generic = _flat(_export_generic_csv(journal))
    for expected in ('\t=DATE', '\t=REF', '\t=5100', '\t=Salary Expense', '\t@PAYE', '\t=EMP', '\t=NAME', '\t@DEPT'):
        assert expected in generic

    peachtree = _flat(_export_peachtree(journal))
    for expected in ('\t=DATE', '\t=REF', '\t=5100', '\t=Salary Expense', '\t@PAYE'):
        assert expected in peachtree

    xero = _flat(_export_xero(journal))
    for expected in ('\t=DATE', '\t=REF', '\t=5100', '\t=Salary Expense', '\t@PAYE'):
        assert expected in xero
    assert any('Payroll +PERIOD' in cell and '@COMPANY' in cell for cell in xero)

    # IIF is tab-delimited plain text: values stay raw so field delimiters are intact.
    iif = _export_quickbooks_iif(journal).get_data(as_text=True)
    trns = next(line for line in iif.splitlines() if line.startswith('TRNS\t'))
    assert trns.startswith('TRNS\tGENERAL JOURNAL\t=DATE\t=5100\t@COMPANY\t100.00\t=REF\t=Salary Expense')
