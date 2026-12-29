"""
Shared test helpers — reusable mocks and fixtures.

Import from this file instead of duplicating setup functions.
"""

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock


def synthetic_pdf_bytes(text='Payslip Synthetic NET PAY'):
    """Return minimal structurally valid single-page PDF bytes for tests.

    The bytes are valid enough for real PDF validators/readers (classic xref,
    complete objects, page tree and a real content stream) while using only
    synthetic test text.
    """
    escaped = text.replace('\\', '\\\\').replace('(', '\\(').replace(')', '\\)')
    stream = f'BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET'.encode('ascii')
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        (
            b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] '
            b'/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>'
        ),
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        b'<< /Length ' + str(len(stream)).encode('ascii') + b' >>\nstream\n' + stream + b'\nendstream',
    ]
    data = bytearray(b'%PDF-1.4\n%\xe2\xe3\xcf\xd3\n')
    offsets = []
    for index, body in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f'{index} 0 obj\n'.encode('ascii'))
        data.extend(body)
        data.extend(b'\nendobj\n')
    xref_offset = len(data)
    data.extend(f'xref\n0 {len(objects) + 1}\n'.encode('ascii'))
    data.extend(b'0000000000 65535 f \n')
    for offset in offsets:
        data.extend(f'{offset:010d} 00000 n \n'.encode('ascii'))
    data.extend(
        f'trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n'.encode('ascii')
    )
    return bytes(data)


def write_synthetic_pdf(path, text='Payslip Synthetic NET PAY'):
    """Write a valid synthetic PDF to *path* and return it as a string."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(synthetic_pdf_bytes(text))
    return str(target)


def terminal_failed_queue(job_id='rq-synthetic-failed'):
    """Return a fake queue whose deterministic job reports a terminal failure."""
    queue = MagicMock()
    job = MagicMock()
    job.get_status.return_value = 'failed'
    queue.fetch_job.return_value = job
    queue.enqueue.return_value = MagicMock(id=job_id)
    return queue


def synthetic_payroll_rules():
    """Return explicit synthetic rates for test fixtures."""
    return {
        'brackets': [
            {'max': 2000, 'rate': '0'},
            {'max': 4000, 'rate': '0.15'},
            {'max': 7000, 'rate': '0.20'},
            {'max': 10000, 'rate': '0.25'},
            {'max': 14000, 'rate': '0.30'},
            {'max': None, 'rate': '0.35'},
        ],
        'personal_relief': 0,
        'pension': {'employee_rate': '0.07', 'employer_rate': '0.11'},
    }


def seed_synthetic_payroll_rule():
    """Give integration fixtures explicit dated tax and pension inputs."""
    from payroll_engine import db
    from payroll_engine.models import TaxRule

    db.session.add(
        TaxRule(
            version_name='synthetic-test-rule',
            effective_date=date(1900, 1, 1),
            status='active',
            rules_json=synthetic_payroll_rules(),
        )
    )
    db.session.commit()


def register_company(client, data, follow_redirects=True):
    """Use both real onboarding steps for fixtures that need a company."""
    values = dict(data)
    phone = values['phone'].replace(' ', '')
    if phone.startswith('0'):
        phone = phone[1:]
    values['phone'] = phone
    response = client.post('/auth/register', data=values, follow_redirects=False)
    assert response.status_code == 302 and response.headers['Location'].endswith('/auth/setup-profile')
    response = client.post(
        '/auth/setup-profile',
        data={
            'first_name': 'Synthetic',
            'middle_name': 'Synthetic',
            'last_name': 'Owner',
            'company_name': data['company_name'],
        },
        follow_redirects=follow_redirects,
    )
    assert response.status_code in (200, 302)
    client.get('/auth/logout')
    return response


def make_user(user_id=1, name='Dawit', role='owner'):
    """Create a mock user."""
    user = MagicMock()
    user.id = user_id
    user.name = name
    user.role = role
    user.get_role_for_company = MagicMock(return_value=role)
    return user


def make_company(company_id=1, name='Test PLC'):
    """Create a mock company."""
    company = MagicMock()
    company.id = company_id
    company.name = name
    company.compliance_deadlines = {}
    return company


def make_run(run_id=1, period='2018-10', company_id=1, status='completed', run_date=None, disbursement_status=None):
    """Create a mock payroll run."""
    run = MagicMock()
    run.id = run_id
    run.period = period
    run.company_id = company_id
    run.status = status
    run.run_date = run_date or date(2026, 8, 1)
    run.disbursement_status = disbursement_status
    return run


def make_employee(emp_id, name, department='IT', phone='0911', tin='123', bank='1000', user_id=None, is_deleted=False):
    """Create a mock employee."""
    emp = MagicMock()
    emp.id = emp_id
    emp.employee_id = f'EMP-{emp_id:03d}'
    emp.name = name
    emp.company_id = 1
    emp.department = department
    emp.phone = phone
    emp.tin = tin
    emp.bank_or_telebirr = bank
    emp.is_deleted = is_deleted
    emp.user_id = user_id
    return emp


def make_payslip(emp_id, gross=10000, tax=1500, pension_emp=700, pension_empr=1100, net=None, payslip_type='regular'):
    """Create a mock payslip."""
    ps = MagicMock()
    ps.employee_id = emp_id
    ps.gross_salary = gross
    ps.tax = tax
    ps.employee_pension = pension_emp
    ps.employer_pension = pension_empr
    ps.net_pay = net if net is not None else gross - tax - pension_emp
    ps.payslip_type = payslip_type
    return ps


def setup_db(company, run=None, employees=None, payslips=None):
    """Set up standard mocks for trust component functions.

    Returns (mock_db, mock_models) with:
    - session.get returning company
    - PayrollRun query chain returning run
    - Employee query returning employees
    - Payslip query returning payslips
    """
    mock_db = MagicMock()
    mock_models = MagicMock()

    # Company lookup
    mock_session = MagicMock()
    mock_session.get.return_value = company
    mock_db.session = mock_session

    # Run chain
    mock_chain = MagicMock()
    mock_chain.first.return_value = run
    mock_models.PayrollRun.query.filter_by.return_value = mock_chain
    mock_chain.filter.return_value = mock_chain
    mock_chain.order_by.return_value = mock_chain
    mock_chain.limit.return_value.all.return_value = [run] if run else []

    # Employees
    mock_models.Employee.query.filter_by.return_value.all.return_value = employees or []
    mock_models.Employee.query.filter_by.return_value.first.return_value = None

    # Payslips
    mock_models.Payslip.query.filter_by.return_value.all.return_value = payslips or []

    # Leave
    mock_models.Leave.query.filter_by.return_value.all.return_value = []
    mock_models.Leave.query.filter_by.return_value.count.return_value = 0

    # Leave balance
    mock_models.LeaveBalance.query.filter_by.return_value.all.return_value = []

    return mock_db, mock_models


def copy_system_items_to_company(company_id):
    """Test fixture: give a company its own copy of each active system item.

    Production never does this (system items are shared, company_id IS NULL;
    companies get COMPANY_TEMPLATE_ITEMS via catalog.seed_company_catalog).
    Engine tests use it to build a company-level basic_salary row. Replaces
    the removed payroll_elements.seed_pay_item_types.
    """
    from payroll_engine import db
    from payroll_engine.models import PayItemType

    system_items = db.session.query(PayItemType).filter(PayItemType.company_id.is_(None), PayItemType.is_active).all()
    have = {k for (k,) in db.session.query(PayItemType.key).filter(PayItemType.company_id == company_id).all()}
    for item in system_items:
        if item.key in have:
            continue
        db.session.add(
            PayItemType(
                company_id=company_id,
                key=item.key,
                name_en=item.name_en,
                name_am=item.name_am,
                classification=item.classification,
                calculation_method=item.calculation_method,
                percent_of_item_key=item.percent_of_item_key,
                rate=item.rate,
                tax_treatment=item.tax_treatment,
                exempt_cap_amount=item.exempt_cap_amount,
                exempt_cap_percent=item.exempt_cap_percent,
                exempt_cap_basis=item.exempt_cap_basis,
                regulation_reference=item.regulation_reference,
                sort_order=item.sort_order,
                is_system=False,
                is_active=True,
                effective_date=item.effective_date,
                end_date=item.end_date,
            )
        )
    db.session.flush()


def salary_change_credentials(password):
    """Authorize a test fixture's salary write using its existing test password."""
    return {'salary_reason': 'correction', 'salary_note': 'Synthetic payroll fixture.', 'password': password}
