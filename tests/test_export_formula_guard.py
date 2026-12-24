"""Regression tests for spreadsheet formula-injection guards on exports.

Every text cell in the guarded CSV/XLSX exports must neutralize leading
formula characters, while numeric XLSX cells stay true numbers and safe
employee identifiers/TINs stay unmodified text.
"""

import csv
import io
from datetime import date, datetime
from decimal import Decimal

import openpyxl
import pytest

from payroll_engine import create_app, db
from payroll_engine.models import AuditLog, Company, Employee, LeaveBalance, PayrollRun, Payslip, User
from payroll_engine.security import prevent_csv_injection


@pytest.fixture
def app():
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
def export_data(app):
    company = Company(name='=EvilCo', tin='=0000000001')
    db.session.add(company)
    db.session.flush()

    owner = User(phone='0911999001', company_id=company.id, role='owner', email='=owner@evil.test')
    owner.set_password('Test1234!')
    db.session.add(owner)
    db.session.flush()

    bad_emp = Employee(
        company_id=company.id,
        employee_id='=EMP001',
        name='=Evil Name',
        phone='=0912345678',
        department='@evil',
        position='+Position',
        start_date=date(2026, 1, 1),
        basic_salary=Decimal('10000.00'),
        allowances=Decimal('2000.00'),
        employee_type='=monthly',
        bank_or_telebirr='-bank',
        tin='=TIN123',
    )
    safe_emp = Employee(
        company_id=company.id,
        employee_id='EMP002',
        name='Safe Person',
        phone='0911000002',
        department='Finance',
        position='Accountant',
        start_date=date(2026, 2, 1),
        basic_salary=Decimal('15000.00'),
        allowances=Decimal('0.00'),
        employee_type='monthly',
        bank_or_telebirr='cbe:123',
        tin='1234567890',
    )
    db.session.add_all([bad_emp, safe_emp])
    db.session.flush()

    run = PayrollRun(
        company_id=company.id,
        reference='\r=PR-EVIL',
        period='=2026-9',
        run_date=date(2026, 9, 1),
        status='locked',
        approved_by=owner.id,
        approved_at=datetime(2026, 9, 2, 12, 0, 0),
    )
    db.session.add(run)
    db.session.flush()

    bad_ps = Payslip(
        payroll_run_id=run.id,
        company_id=company.id,
        employee_id=bad_emp.id,
        gross_salary=Decimal('12000.00'),
        tax=Decimal('1500.00'),
        employee_pension=Decimal('700.00'),
        employer_pension=Decimal('1100.00'),
        net_pay=Decimal('9800.00'),
        taxable_income=Decimal('12000.00'),
        line_items=[{'item_key': 'basic_salary', 'classification': 'earning', 'earned_amount': '10000.00'}],
        payslip_type='=regular',
    )
    safe_ps = Payslip(
        payroll_run_id=run.id,
        company_id=company.id,
        employee_id=safe_emp.id,
        gross_salary=Decimal('15000.00'),
        tax=Decimal('2000.00'),
        employee_pension=Decimal('1050.00'),
        employer_pension=Decimal('1650.00'),
        net_pay=Decimal('11950.00'),
        taxable_income=Decimal('15000.00'),
        line_items=[{'item_key': 'basic_salary', 'classification': 'earning', 'earned_amount': '15000.00'}],
    )
    db.session.add_all([bad_ps, safe_ps])
    db.session.commit()
    return {'company_id': company.id, 'owner_id': owner.id, 'bad_payslip_id': bad_ps.id, 'safe_payslip_id': safe_ps.id}


def _xlsx_sheet(data):
    return openpyxl.load_workbook(io.BytesIO(data)).active


def _xlsx_row(ws, name, name_label):
    headers = {ws.cell(row=5, column=col).value: col for col in range(1, ws.max_column + 1)}
    name_col = headers[name_label]
    for row in range(6, ws.max_row + 1):
        if ws.cell(row=row, column=name_col).value == name:
            return {label: ws.cell(row=row, column=col) for label, col in headers.items()}
    raise AssertionError(f'XLSX row for {name!r} not found')


def _csv_rows(data):
    text = data.decode('utf-8') if isinstance(data, bytes) else data
    return list(csv.reader(io.StringIO(text, newline='')))


def _login(client, user_id):
    with client.session_transaction() as sess:
        sess['_user_id'] = str(user_id)
        sess['_fresh'] = True


def _payslips(data):
    return [
        db.session.get(Payslip, data['bad_payslip_id']),
        db.session.get(Payslip, data['safe_payslip_id']),
    ]


def test_prevent_csv_injection_blocks_leading_newline_and_carriage_return():
    assert prevent_csv_injection('\n=CMD') == '\t\n=CMD'
    assert prevent_csv_injection('\n') == '\t\n'
    assert prevent_csv_injection('\r=CMD') == '\t\r=CMD'
    assert prevent_csv_injection('\r') == '\t\r'
    for prefix in ('=', '+', '-', '@', '\t'):
        assert prevent_csv_injection(prefix + 'CMD') == '\t' + prefix + 'CMD'
    assert prevent_csv_injection('Safe') == 'Safe'


def test_erca_xlsx_guards_text_and_preserves_numeric_cells(app, export_data, monkeypatch):
    from payroll_engine import report_templates
    from payroll_engine.reports import generate_erca_report

    company = db.session.get(Company, export_data['company_id'])
    payslips = _payslips(export_data)

    # Default template path: title/name/TIN guarded, numeric cells stay numeric.
    default_ws = _xlsx_sheet(generate_erca_report(payslips, company.name, '=Sep 2026'))
    assert default_ws['A1'].value == '\t=EvilCo'
    assert default_ws['A1'].data_type == 's'
    default_bad = _xlsx_row(default_ws, '\t=Evil Name', 'Employee Full Name')
    assert default_bad['Employee Full Name'].data_type == 's'
    assert default_bad['TIN'].value == '\t=TIN123'
    assert default_bad['TIN'].data_type == 's'
    assert default_bad['Basic Salary'].data_type == 'n'
    assert Decimal(str(default_bad['Basic Salary'].value)) == Decimal('10000')
    assert default_bad['Tax withheld'].data_type == 'n'
    assert Decimal(str(default_bad['Tax withheld'].value)) == Decimal('1500')
    default_safe = _xlsx_row(default_ws, 'Safe Person', 'Employee Full Name')
    assert default_safe['TIN'].value == '1234567890'
    assert default_safe['TIN'].data_type == 's'
    assert default_safe['Basic Salary'].data_type == 'n'
    assert Decimal(str(default_safe['Basic Salary'].value)) == Decimal('15000')

    # Template path: custom header labels/static cells and all text columns guarded.
    columns = [
        {'key': 'row_number', 'label': '=No.', 'data_path': '_row_number'},
        {'key': 'employee_name', 'label': 'Name', 'data_path': 'employee.name'},
        {'key': 'employee_id', 'label': 'Employee ID', 'data_path': 'employee.employee_id'},
        {'key': 'tin', 'label': 'TIN', 'data_path': 'employee.tin'},
        {'key': 'department', 'label': 'Department', 'data_path': 'employee.department'},
        {'key': 'basic_salary', 'label': 'Basic Salary', 'data_path': 'employee.basic_salary'},
        {'key': 'gross_salary', 'label': 'Gross Salary', 'data_path': 'gross'},
        {'key': 'tax_withheld', 'label': 'Tax withheld', 'data_path': 'tax'},
        {'key': 'net_pay', 'label': 'Net Pay', 'data_path': 'net'},
        {'key': 'memo', 'label': '=Memo', 'data_path': 'memo', 'static_value': '+STATIC'},
    ]
    monkeypatch.setattr(report_templates, 'get_enabled_columns', lambda *_args: columns)
    ws = _xlsx_sheet(generate_erca_report(payslips, company.name, '=Sep 2026', company=company))
    assert ws['A1'].value == '\t=EvilCo'
    assert ws['A1'].data_type == 's'
    assert ws.cell(row=5, column=1).value == '\t=No.'
    assert ws.cell(row=5, column=1).data_type == 's'
    assert ws.cell(row=5, column=10).value == '\t=Memo'
    assert ws.cell(row=5, column=10).data_type == 's'

    bad = _xlsx_row(ws, '\t=Evil Name', 'Name')
    assert bad['Name'].data_type == 's'
    assert bad['Employee ID'].value == '\t=EMP001'
    assert bad['Employee ID'].data_type == 's'
    assert bad['TIN'].value == '\t=TIN123'
    assert bad['TIN'].data_type == 's'
    assert bad['Department'].value == '\t@evil'
    assert bad['Department'].data_type == 's'
    assert bad['\t=Memo'].value == '\t+STATIC'
    assert bad['\t=Memo'].data_type == 's'
    for label, expected in (
        ('Basic Salary', Decimal('10000')),
        ('Gross Salary', Decimal('12000')),
        ('Tax withheld', Decimal('1500')),
        ('Net Pay', Decimal('9800')),
    ):
        assert bad[label].data_type == 'n', label
        assert Decimal(str(bad[label].value)) == expected, label

    safe = _xlsx_row(ws, 'Safe Person', 'Name')
    assert safe['Employee ID'].value == 'EMP002'
    assert safe['Employee ID'].data_type == 's'
    assert safe['TIN'].value == '1234567890'
    assert safe['TIN'].data_type == 's'
    for label, expected in (
        ('Basic Salary', Decimal('15000')),
        ('Gross Salary', Decimal('15000')),
        ('Tax withheld', Decimal('2000')),
        ('Net Pay', Decimal('11950')),
    ):
        assert safe[label].data_type == 'n', label
        assert Decimal(str(safe[label].value)) == expected, label


def test_erca_csv_guards_all_text_columns(app, export_data):
    from payroll_engine.reports import _generate_erca_csv

    company = db.session.get(Company, export_data['company_id'])
    rows = _csv_rows(_generate_erca_csv(_payslips(export_data), company.name, '=Sep 2026'))
    assert rows[0][0] == 'ERCA Tax Filing Report'
    assert rows[0][1] == '\t=EvilCo'
    assert rows[0][2] == '\t=Sep 2026'

    header = rows[1]
    index = {label: col for col, label in enumerate(header)}
    bad = next(row for row in rows[2:] if row and row[index['Employee Full Name']] == '\t=Evil Name')
    assert bad[index['TIN']] == '\t=TIN123'
    assert bad[index['Basic Salary']] == '10000.00'
    assert bad[index['Tax withheld']] == '1500.00'
    assert bad[index['Net Pay']] == '9800.00'
    assert not bad[index['Basic Salary']].startswith('\t')

    safe = next(row for row in rows[2:] if row and row[index['Employee Full Name']] == 'Safe Person')
    assert safe[index['TIN']] == '1234567890'
    assert safe[index['Basic Salary']] == '15000.00'
    assert safe[index['Tax withheld']] == '2000.00'
    assert safe[index['Net Pay']] == '11950.00'


def test_pension_xlsx_and_csv_guard_text_and_preserve_numbers(app, export_data):
    from payroll_engine.reports import _generate_pension_csv, generate_pension_report

    company = db.session.get(Company, export_data['company_id'])
    payslips = _payslips(export_data)

    ws = _xlsx_sheet(generate_pension_report(payslips, company.name, '=Sep 2026'))
    assert ws['A1'].value == '\t=EvilCo'
    assert ws['A1'].data_type == 's'
    bad = _xlsx_row(ws, '\t=Evil Name', 'Employee Name')
    assert bad['Employee ID'].value == '\t=EMP001'
    assert bad['Employee ID'].data_type == 's'
    assert bad['Employee Name'].data_type == 's'
    for label, expected in (
        ('Basic Salary', Decimal('10000')),
        ('Employee 7%', Decimal('700')),
        ('Employer 11%', Decimal('1100')),
        ('Total', Decimal('1800')),
    ):
        assert bad[label].data_type == 'n', label
        assert Decimal(str(bad[label].value)) == expected, label
    safe = _xlsx_row(ws, 'Safe Person', 'Employee Name')
    assert safe['Employee ID'].value == 'EMP002'
    assert safe['Employee ID'].data_type == 's'
    assert safe['Basic Salary'].data_type == 'n'
    assert Decimal(str(safe['Basic Salary'].value)) == Decimal('15000')

    rows = _csv_rows(_generate_pension_csv(payslips, company.name, '=Sep 2026'))
    assert rows[0][1] == '\t=EvilCo'
    assert rows[0][2] == '\t=Sep 2026'
    bad_row = next(row for row in rows[2:] if len(row) >= 3 and row[2] == '\t=Evil Name')
    assert bad_row[1] == '\t=EMP001'
    assert bad_row[3] == '10000.00'
    assert bad_row[4] == '700.00'
    assert bad_row[5] == '1100.00'
    assert bad_row[6] == '1800.00'
    safe_row = next(row for row in rows[2:] if len(row) >= 3 and row[2] == 'Safe Person')
    assert safe_row[1] == 'EMP002'
    assert safe_row[3] == '15000.00'


def test_yearly_xlsx_and_csv_guard_text_and_preserve_numbers(app, export_data):
    from payroll_engine.reports import _generate_yearly_csv, generate_yearly_summary

    company = db.session.get(Company, export_data['company_id'])
    payslips = _payslips(export_data)

    ws = _xlsx_sheet(generate_yearly_summary(payslips, company.name, 2026))
    assert ws['A1'].value == '\t=EvilCo'
    assert ws['A1'].data_type == 's'
    bad = _xlsx_row(ws, '\t=Evil Name', 'Employee Name')
    assert bad['Employee ID'].value == '\t=EMP001'
    assert bad['Employee ID'].data_type == 's'
    assert bad['Employee Name'].data_type == 's'
    for label, expected in (
        ('Total Gross', Decimal('12000')),
        ('Total Pension', Decimal('700')),
        ('Total Tax', Decimal('1500')),
        ('Total Net', Decimal('9800')),
    ):
        assert bad[label].data_type == 'n', label
        assert Decimal(str(bad[label].value)) == expected, label
    safe = _xlsx_row(ws, 'Safe Person', 'Employee Name')
    assert safe['Employee ID'].value == 'EMP002'
    assert safe['Employee ID'].data_type == 's'
    assert safe['Total Gross'].data_type == 'n'
    assert Decimal(str(safe['Total Gross'].value)) == Decimal('15000')

    rows = _csv_rows(_generate_yearly_csv(payslips, company.name, 2026))
    assert rows[0][1] == '\t=EvilCo'
    bad_row = next(row for row in rows[2:] if len(row) >= 3 and row[2] == '\t=Evil Name')
    assert bad_row[1] == '\t=EMP001'
    assert bad_row[3] == '12000.00'
    assert bad_row[4] == '700.00'
    assert bad_row[5] == '1500.00'
    assert bad_row[6] == '9800.00'
    safe_row = next(row for row in rows[2:] if len(row) >= 3 and row[2] == 'Safe Person')
    assert safe_row[1] == 'EMP002'
    assert safe_row[3] == '15000.00'


def test_payroll_history_export_route_guards_text_cells(app, export_data):
    client = app.test_client()
    _login(client, export_data['owner_id'])
    response = client.get('/payroll/export')
    assert response.status_code == 200
    rows = _csv_rows(response.data)
    assert rows[0][0] == 'Reference'
    assert rows[1] == [
        '\t\r=PR-EVIL',
        '\t=2026-9',
        '2026-09-01',
        'locked',
        '2',
        '27000.00',
        '3500.00',
        '1750.00',
        '2750.00',
        '21750.00',
        '2026-09-02T12:00:00',
        '\t=owner@evil.test',
    ]


def test_payslips_export_route_guards_text_cells(app, export_data):
    client = app.test_client()
    _login(client, export_data['owner_id'])
    response = client.get('/payroll/payslips/export')
    assert response.status_code == 200
    rows = _csv_rows(response.data)
    header = rows[0]
    index = {label: col for col, label in enumerate(header)}

    bad = next(row for row in rows[1:] if row and row[index['Employee Name']] == '\t=Evil Name')
    assert bad[index['Period']] == '\t=2026-9'
    assert bad[index['Run Reference']] == '\t\r=PR-EVIL'
    assert bad[index['Employee ID']] == '\t=EMP001'
    assert bad[index['Department']] == '\t@evil'
    assert bad[index['Basic Salary']] == '10000.00'
    assert bad[index['Gross Salary']] == '12000.00'
    assert bad[index['Pension (Employee 7%)']] == '700.00'
    assert bad[index['Pension (Employer 11%)']] == '1100.00'
    assert bad[index['Taxable Income']] == '12000.00'
    assert bad[index['Income Tax']] == '1500.00'
    assert bad[index['Total Deductions']] == '2200.00'
    assert bad[index['Net Pay']] == '9800.00'
    assert bad[index['Bank Account']] == '\t-bank'
    assert bad[index['Payslip Type']] == '\t=regular'
    assert bad[index['Status']] == 'locked'
    for label in (
        'Basic Salary',
        'Gross Salary',
        'Pension (Employee 7%)',
        'Pension (Employer 11%)',
        'Taxable Income',
        'Income Tax',
        'Total Deductions',
        'Net Pay',
    ):
        assert not bad[index[label]].startswith('\t'), label

    safe = next(row for row in rows[1:] if row and row[index['Employee Name']] == 'Safe Person')
    assert safe[index['Employee ID']] == 'EMP002'
    assert safe[index['Department']] == 'Finance'
    assert safe[index['Basic Salary']] == '15000.00'
    assert safe[index['Gross Salary']] == '15000.00'
    assert safe[index['Bank Account']] == 'cbe:123'
    assert safe[index['Payslip Type']] == 'regular'


def test_employees_export_route_guards_text_cells(app, export_data):
    client = app.test_client()
    _login(client, export_data['owner_id'])
    response = client.get('/employees/export')
    assert response.status_code == 200
    rows = _csv_rows(response.data)
    header = rows[0]
    index = {label: col for col, label in enumerate(header)}

    bad = next(row for row in rows[1:] if row and row[index['Name']] == '\t=Evil Name')
    assert bad[index['Employee ID']] == '\t=EMP001'
    assert bad[index['Phone']] == '\t=0912345678'
    assert bad[index['Department']] == '\t@evil'
    assert bad[index['Position']] == '\t+Position'
    assert bad[index['Start Date']] == '2026-01-01'
    assert bad[index['Basic Salary']] == '10000.00'
    assert bad[index['Allowances']] == '2000.00'
    assert bad[index['Employee Type']] == '\t=monthly'
    assert bad[index['Bank/Telebirr']] == '\t-bank'
    assert bad[index['TIN']] == '\t=TIN123'
    assert not bad[index['Basic Salary']].startswith('\t')
    assert not bad[index['Allowances']].startswith('\t')

    safe = next(row for row in rows[1:] if row and row[index['Name']] == 'Safe Person')
    assert safe[index['Employee ID']] == 'EMP002'
    assert safe[index['Phone']] == '0911000002'
    assert safe[index['Department']] == 'Finance'
    assert safe[index['Position']] == 'Accountant'
    assert safe[index['Start Date']] == '2026-02-01'
    assert safe[index['Basic Salary']] == '15000.00'
    assert safe[index['Allowances']] == '0.00'
    assert safe[index['Employee Type']] == 'monthly'
    assert safe[index['Bank/Telebirr']] == 'cbe:123'
    assert safe[index['TIN']] == '1234567890'


def test_leave_balances_export_route_guards_text_cells(app, export_data):
    with app.app_context():
        bad_emp = Employee.query.filter_by(
            company_id=export_data['company_id'], employee_id='=EMP001'
        ).one()
        db.session.add(
            LeaveBalance(
                company_id=export_data['company_id'],
                employee_id=bad_emp.id,
                leave_type='\n=annual',
                year=2026,
                entitled=14,
                taken=2,
            )
        )
        db.session.commit()

    client = app.test_client()
    _login(client, export_data['owner_id'])
    response = client.get('/reports/export/leave-balances')
    assert response.status_code == 200
    rows = _csv_rows(response.data)
    assert rows[0] == ['Employee ID', 'Name', 'Leave Type', 'Balance (days)']

    bad = next(row for row in rows[1:] if row[0] == '\t=EMP001')
    assert bad == ['\t=EMP001', '\t=Evil Name', '\t\n=annual', '12']
    safe = next(row for row in rows[1:] if row[0] == 'EMP002')
    assert safe == ['EMP002', 'Safe Person', 'N/A', '0']


def test_audit_log_export_route_guards_text_cells(app, export_data):
    with app.app_context():
        db.session.add_all(
            [
                AuditLog(
                    company_id=export_data['company_id'],
                    user_id=export_data['owner_id'],
                    action='\n=DELETE',
                    timestamp=datetime(2026, 9, 3, 10, 0, 0),
                    details='=details',
                ),
                AuditLog(
                    company_id=export_data['company_id'],
                    user_id=None,
                    action='VIEW',
                    timestamp=datetime(2026, 9, 4, 10, 0, 0),
                    details={'note': 'safe'},
                ),
            ]
        )
        db.session.commit()

    client = app.test_client()
    _login(client, export_data['owner_id'])
    response = client.get('/reports/export/audit-log')
    assert response.status_code == 200
    rows = _csv_rows(response.data)
    assert rows[0] == ['Timestamp', 'User ID', 'Action', 'Details']

    bad = next(row for row in rows[1:] if row[2] == '\t\n=DELETE')
    assert bad[1] == str(export_data['owner_id'])
    assert bad[3] == '\t=details'
    safe = next(row for row in rows[1:] if row[2] == 'VIEW')
    assert safe[3] == "{'note': 'safe'}"


def test_analytics_export_route_guards_department_and_employee_text(app, export_data):
    client = app.test_client()
    _login(client, export_data['owner_id'])
    response = client.get('/reports/analytics/export?year=2026')
    assert response.status_code == 200
    rows = _csv_rows(response.data)

    department_header = next(i for i, row in enumerate(rows) if row and row[0] == 'Department')
    dept_rows = {}
    for row in rows[department_header + 1 :]:
        if not row or row[0] == 'OVERTIME BY MONTH':
            break
        dept_rows[row[0]] = row
    assert dept_rows['\t@evil'] == ['\t@evil', '1', '12000.00', '1500.00', '700.00', '9800.00', '12000.00']
    assert dept_rows['Finance'] == ['Finance', '1', '15000.00', '2000.00', '1050.00', '11950.00', '15000.00']

    leave_header = next(i for i, row in enumerate(rows) if row and row[0] == 'Employee')
    leave_rows = [row for row in rows[leave_header + 1 :] if row]
    assert ['\t=Evil Name', '\t@evil', '0', '0'] in leave_rows
    assert ['Safe Person', 'Finance', '0', '0'] in leave_rows


def test_tax_certificate_download_guards_period_and_header_text(app, export_data):
    with app.app_context():
        bad_emp = Employee.query.filter_by(
            company_id=export_data['company_id'], employee_id='=EMP001'
        ).one()
        owner = db.session.get(User, export_data['owner_id'])
        bad_emp.user_id = owner.id
        run = PayrollRun(
            company_id=export_data['company_id'],
            reference='=CERT-RUN',
            period='\n=2026-10',
            run_date=date(2026, 10, 1),
            status='completed',
        )
        db.session.add(run)
        db.session.flush()
        db.session.add(
            Payslip(
                payroll_run_id=run.id,
                company_id=export_data['company_id'],
                employee_id=bad_emp.id,
                gross_salary=Decimal('5000.00'),
                tax=Decimal('0.00'),
                employee_pension=Decimal('350.00'),
                employer_pension=Decimal('550.00'),
                net_pay=Decimal('4650.00'),
                taxable_income=Decimal('4650.00'),
            )
        )
        db.session.commit()

    client = app.test_client()
    _login(client, export_data['owner_id'])
    response = client.get('/portal/tax-certificate/download?year=2026')
    assert response.status_code == 200
    rows = _csv_rows(response.data)
    assert rows[0] == ['Tax Certificate']
    assert rows[1] == ['Company: =EvilCo']
    assert rows[2] == ['Employee: =Evil Name']
    assert rows[3] == ['Employee ID: =EMP001']
    assert rows[4] == ['TIN: =TIN123']
    assert rows[5] == ['Tax Year: 2026']
    period_row = next(row for row in rows if len(row) == 5 and row[0].startswith('\t'))
    assert period_row == ['\t\n=2026-10', '5000.00', '0.00', '350.00', '4650.00']


def test_accounting_csv_exports_guard_text_and_leave_quickbooks_iif_untouched():
    from payroll_engine.accounting_bp import (
        _export_generic_csv,
        _export_peachtree,
        _export_quickbooks_iif,
        _export_xero,
    )

    journal = {
        'reference': '=REF-001',
        'period': '=2026-09',
        'date': '=2026-09-01',
        'company': '@EvilCo',
        'entries': [
            {
                'employee_id': '=EMP001',
                'employee_name': '+Evil Name',
                'department': '-Dept',
                'gross': Decimal('10000.00'),
                'tax': Decimal('1500.00'),
                'pension_employee': Decimal('700.00'),
                'pension_employer': Decimal('1100.00'),
                'net_pay': Decimal('7800.00'),
            }
        ],
        'totals': {
            'gross': Decimal('10000.00'),
            'tax': Decimal('1500.00'),
            'pension_employee': Decimal('700.00'),
            'pension_employer': Decimal('1100.00'),
            'net': Decimal('7800.00'),
        },
        'journal_lines': [
            {
                'account': '=5100',
                'name': '=Salary Expense',
                'debit': Decimal('10000.00'),
                'credit': Decimal('0'),
                'type': 'expense',
            },
            {
                'account': '-2100',
                'name': '@PAYE Tax Payable',
                'debit': Decimal('0'),
                'credit': Decimal('10000.00'),
                'type': 'liability',
            },
        ],
    }

    generic = _csv_rows(_export_generic_csv(journal).get_data())
    debit_line = generic[1]
    assert debit_line[:5] == [
        '\t=2026-09-01',
        '\t=REF-001',
        '\t=5100',
        '\t=Salary Expense',
        'Payroll =2026-09',
    ]
    assert debit_line[5] == '10000.00'
    assert debit_line[6] == ''
    credit_line = generic[2]
    assert credit_line[:5] == [
        '\t=2026-09-01',
        '\t=REF-001',
        '\t-2100',
        '\t@PAYE Tax Payable',
        'Payroll =2026-09',
    ]
    assert credit_line[5] == ''
    assert credit_line[6] == '10000.00'
    entry_row = next(row for row in generic if len(row) == 8 and row[0] == '\t=EMP001')
    assert entry_row[1:3] == ['\t+Evil Name', '\t-Dept']
    assert entry_row[3:] == ['10000.00', '1500.00', '700.00', '1100.00', '7800.00']

    peachtree = _csv_rows(_export_peachtree(journal).get_data())
    assert peachtree[1][:4] == ['\t=2026-09-01', '\t=REF-001', '\t=5100', '\t=Salary Expense']
    assert peachtree[1][4:] == ['10000.00', '0.00']
    assert peachtree[2][:4] == ['\t=2026-09-01', '\t=REF-001', '\t-2100', '\t@PAYE Tax Payable']
    assert peachtree[2][4:] == ['0.00', '10000.00']

    xero = _csv_rows(_export_xero(journal).get_data())
    assert xero[1][:5] == [
        '\t=2026-09-01',
        '\t=REF-001',
        '\t=5100',
        '\t=Salary Expense',
        'Payroll =2026-09 — @EvilCo',
    ]
    assert xero[1][5:8] == ['10000.00', '', 'Tax Exempt']
    assert xero[2][:5] == [
        '\t=2026-09-01',
        '\t=REF-001',
        '\t-2100',
        '\t@PAYE Tax Payable',
        'Payroll =2026-09 — @EvilCo',
    ]
    assert xero[2][5:8] == ['', '10000.00', 'No Tax']

    expected_iif = (
        '!TRNS\tTRNSTYPE\tDATE\tACCNT\tNAME\tAMOUNT\tDOCNUM\tMEMO\n'
        '!SPL\tTRNSTYPE\tDATE\tACCNT\tNAME\tAMOUNT\tDOCNUM\tMEMO\n'
        '!ENDTRNS\n'
        'TRNS\tGENERAL JOURNAL\t=2026-09-01\t=5100\t@EvilCo\t10000.00\t=REF-001\t=Salary Expense\n'
        'SPL\tGENERAL JOURNAL\t=2026-09-01\t-2100\t@EvilCo\t-10000.00\t=REF-001\t@PAYE Tax Payable\n'
        'ENDTRNS\n'
    )
    assert _export_quickbooks_iif(journal).get_data(as_text=True) == expected_iif
