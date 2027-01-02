"""Payroll workflow service — orchestrates CSV parsing, validation, and draft creation.

Routes in main.py delegate to this module so they stay thin.
"""

import math
import os
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from payroll_engine.excel_import import HEADER_ALIASES
from payroll_engine.payroll import calculate_payroll
from payroll_engine.tax import calculate_tax_breakdown

_CANONICAL_PAYROLL_FIELDS = frozenset(
    {
        'employee_id',
        'name',
        'phone',
        'department',
        'position',
        'start_date',
        'basic_salary',
        'allowances',
        'bank_account',
        'bank_or_telebirr',
        'tin',
        'fayda_fin',
    }
)
_PAY_FIELDS = frozenset({'basic_salary', 'allowances'})

# Alias precedence for identity, name and bank columns. Ranks are fixed by
# meaning, never by header order, so two files with the same columns always pick
# the same winning column regardless of where the columns sit.
_EMPLOYEE_ID_ALIAS_PRIORITY = {
    'staff_id': 1,
    'emp_id': 2,
    'emp_code': 3,
}
_EMPLOYEE_ID_SPECIFIC_ALIASES = frozenset(_EMPLOYEE_ID_ALIAS_PRIORITY)
_NAME_ALIAS_PRIORITY = {
    'full_name': 1,
    'employee_name': 2,
    'first_name': 3,
    'fname': 3,
}
_BANK_ACCOUNT_ALIAS_PRIORITY = {
    'bank_account_number': 1,
    'account_no': 2,
    'account': 3,
    'bank': 4,
}
_CSV_READABLE_FIELDS = frozenset({'employee_id', 'name'})
_CSV_BANK_ACCOUNT_ALIASES = frozenset({'bank_account_number', 'account_no', 'account'})

_CURRENCY_CODE_RE = re.compile(r'(?i)(?<![a-z])(?:etb|birr|br)\.?(?![a-z])')
_TRAILING_SLASH_DASH_RE = re.compile(r'/\-\s*$')
_MONEY_SEPARATOR_RE = re.compile(r'[\s,\u00a0\u202f\u2009\u2007]+')


class UnrecognisedPayrollColumnError(ValueError):
    """An uploaded file has an unrecognised column holding non-zero amounts."""


class ConflictingEmployeeIdColumnsError(ValueError):
    """Specific employee ID columns disagree and there is no employee_id column."""


def _header_key(name: str) -> str:
    text = str(name or '').strip().lower()
    text = re.sub(r'[^a-z0-9_]', '_', text)
    return re.sub(r'_+', '_', text).strip('_')


def _is_row_number_header(name: str) -> bool:
    raw = str(name or '').strip().lower()
    if not raw:
        return False
    if raw == '#':
        return True
    compact = re.sub(r'[\s._/#-]+', '', raw)
    return compact in {
        'no',
        'nr',
        'sn',
        'sno',
        'number',
        'serial',
        'serialno',
        'serialnumber',
        'sr',
        'srno',
        'seq',
        'seqno',
        'sequence',
        'rowno',
        'rownumber',
    }


def _holds_nonzero_number(value) -> bool:
    """True when an unrecognised-column value is a non-zero amount.

    Supports plain numbers plus currency-marked amounts such as ``3,000 Br``,
    ``Br 3000``, ``BIRR 3000``, ``3000/-``, ``$300`` and non-breaking-space
    thousands. This is only used for unrecognised/extra columns; recognised
    salary columns keep using their existing parsers unchanged.
    """
    if value is None or isinstance(value, bool):
        return False
    if isinstance(value, (int, float, Decimal)):
        try:
            amount = Decimal(str(value))
        except (InvalidOperation, ValueError):
            return False
        return amount.is_finite() and amount != 0
    text = str(value).strip()
    if not text:
        return False
    cleaned = _TRAILING_SLASH_DASH_RE.sub('', text)
    cleaned = _CURRENCY_CODE_RE.sub(' ', cleaned)
    cleaned = cleaned.replace('$', ' ')
    cleaned = _MONEY_SEPARATOR_RE.sub('', cleaned)
    if not cleaned:
        return False
    try:
        amount = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return False
    return amount.is_finite() and amount != 0


def _build_column_specs(headers, *, is_excel: bool) -> list[dict]:
    specs = []
    for index, header in enumerate(headers):
        raw_header = '' if header is None else str(header)
        display = raw_header.strip()
        normalized = _header_key(raw_header)
        row_number = _is_row_number_header(display)
        mapped_field = None
        can_read = False
        if not row_number:
            mapped = HEADER_ALIASES.get(normalized, normalized) if normalized else ''
            if mapped in _CANONICAL_PAYROLL_FIELDS:
                mapped_field = mapped
                if mapped == 'bank_account' and normalized == 'bank_account':
                    # Issue #216: bank_account / "Bank Account" columns are
                    # never read or written by uploads. Saved employee bank
                    # details are preserved; report the column as not read.
                    can_read = False
                elif is_excel or raw_header in _CANONICAL_PAYROLL_FIELDS:
                    can_read = True
                elif mapped in _CSV_READABLE_FIELDS:
                    # Identity and name aliases are read in CSV too so column
                    # precedence works for both supported upload formats. Other
                    # CSV aliases keep today's unread/warn behaviour.
                    can_read = True
        specs.append(
            {
                'position': index + 1,
                'raw': raw_header,
                'display': display,
                'normalized': normalized,
                'row_number': row_number,
                'mapped_field': mapped_field,
                'can_read': can_read,
            }
        )
    return specs


def _column_priority(spec: dict) -> tuple:
    """Order columns with the same mapped field by meaning, then position."""
    field = spec['mapped_field']
    normalized = spec['normalized']
    exact_rank = 0 if spec['display'] == field else 1
    if field == 'employee_id':
        if normalized == 'employee_id':
            tier = (0, exact_rank)
        elif normalized in _EMPLOYEE_ID_SPECIFIC_ALIASES:
            tier = (1, _EMPLOYEE_ID_ALIAS_PRIORITY[normalized])
        elif normalized == 'id':
            tier = (2, 0)
        else:
            tier = (3, 0)
    elif field == 'name':
        if normalized == 'name':
            tier = (0, exact_rank)
        elif normalized in _NAME_ALIAS_PRIORITY:
            tier = (1, _NAME_ALIAS_PRIORITY[normalized])
        else:
            tier = (2, 0)
    elif field == 'bank_account':
        if normalized == 'bank_account':
            tier = (0, exact_rank)
        elif normalized in _BANK_ACCOUNT_ALIAS_PRIORITY:
            tier = (1, _BANK_ACCOUNT_ALIAS_PRIORITY[normalized])
        else:
            tier = (2, 0)
    else:
        tier = (0 if spec['display'] == field else 1, 0 if normalized == field else 1)
    return (*tier, spec['position'])


def _check_employee_id_column_conflicts(header_specs: list[dict], data_rows: list[list]) -> None:
    """Refuse files where specific employee ID columns disagree.

    The check only applies when there is no canonical ``employee_id`` column;
    an explicit canonical column always wins.
    """
    canonical = [
        spec
        for spec in header_specs
        if spec['mapped_field'] == 'employee_id' and spec['can_read'] and spec['normalized'] == 'employee_id'
    ]
    if canonical:
        return
    specific = [
        spec
        for spec in header_specs
        if spec['mapped_field'] == 'employee_id'
        and spec['can_read']
        and spec['normalized'] in _EMPLOYEE_ID_SPECIFIC_ALIASES
    ]
    if len(specific) < 2:
        return
    for row_idx, row in enumerate(data_rows, start=2):
        values = []
        for spec in specific:
            index = spec['position'] - 1
            raw = row[index] if index < len(row) else None
            values.append((spec, '' if _is_blank_cell(raw) else str(raw).strip()))
        nonblank = {value for _spec, value in values if value}
        if len(nonblank) > 1:
            columns = ', '.join(f'{_column_label(spec)} (column {spec["position"]})' for spec, _value in values)
            raise ConflictingEmployeeIdColumnsError(
                f'Employee ID columns disagree on row {row_idx}: {columns}. '
                'Keep one employee ID column, or include an employee_id column to choose the winner.'
            )


def _assign_column_roles(specs: list[dict]) -> dict[str, dict]:
    groups: dict[str, list[dict]] = {}
    for spec in specs:
        if spec['mapped_field']:
            groups.setdefault(spec['mapped_field'], []).append(spec)

    primary_by_field: dict[str, dict] = {}
    primary_positions = set()
    duplicates: dict[int, dict] = {}
    unread_by_field: dict[int, str] = {}
    for field, group in groups.items():
        readable = [spec for spec in group if spec['can_read']]
        if field == 'bank_account' and any(spec['normalized'] == 'bank' for spec in group):
            # When a Bank (bank-name) column is present alongside an account
            # number spelling in CSV, read the account column and let the
            # precedence rule prefer it. A lone CSV spelling stays unread.
            readable = [spec for spec in group if spec['can_read'] or spec['normalized'] in _CSV_BANK_ACCOUNT_ALIASES]
        if not readable:
            # CSV aliases/spellings of canonical fields are not read today.
            # Keep that behaviour; they must not be mistaken for unknown money
            # columns (especially non-pay fields such as TIN or phone).
            for spec in group:
                unread_by_field[spec['position']] = field
            continue
        if field in {'employee_id', 'name', 'bank_account'}:
            primary = min(readable, key=_column_priority)
        else:
            exact = [spec for spec in readable if spec['display'] == field]
            canonical = [spec for spec in readable if spec['normalized'] == field]
            primary = exact[0] if exact else (canonical[0] if canonical else readable[0])
        primary_by_field[field] = primary
        primary_positions.add(primary['position'])
        for spec in group:
            if spec is not primary:
                duplicates[spec['position']] = primary

    for spec in specs:
        if spec['row_number']:
            spec['role'] = 'row_number'
        elif spec['position'] in primary_positions:
            spec['role'] = 'primary'
        elif spec['position'] in duplicates:
            spec['role'] = 'duplicate'
            spec['primary'] = duplicates[spec['position']]
        elif spec['position'] in unread_by_field:
            spec['role'] = 'unread'
            spec['mapped_field'] = unread_by_field[spec['position']]
        else:
            spec['role'] = 'unknown'
    return primary_by_field


def _is_blank_cell(value) -> bool:
    return value is None or (isinstance(value, str) and value.strip() == '')


def _extra_column_specs(header_count: int, rows: list[list]) -> list[dict]:
    extras = []
    max_width = max((len(row) for row in rows), default=0)
    for index in range(header_count, max_width):
        if any(index < len(row) and row[index] is not None and str(row[index]).strip() != '' for row in rows):
            extras.append(
                {
                    'position': index + 1,
                    'raw': '',
                    'display': '',
                    'normalized': '',
                    'row_number': False,
                    'mapped_field': None,
                    'can_read': False,
                    'role': 'unknown',
                    'extra': True,
                }
            )
    return extras


def _column_label(spec: dict) -> str:
    if spec['display']:
        return spec['display']
    if spec.get('extra'):
        return f'column {spec["position"]} (no header)'
    return f'column {spec["position"]} (blank header)'


def _looks_like_payroll_header(line: str) -> bool:
    import csv as csv_module

    try:
        row = next(csv_module.reader([line]))
    except Exception:
        return False
    keys = {_header_key(cell) for cell in row}
    required = {'employee_id', 'name', 'basic_salary', 'allowances'}
    return required.issubset(keys)


def _template_comment_or_blank(line: str) -> bool:
    """True for lines shipped by the CSV template that carry no data.

    Handles blank lines, '#' comments, and quoted comments like
    '"# supported banks: cbe, dashen, awash, telebirr"'.
    """
    s = line.strip()
    if not s:
        return True
    if s.startswith('"'):
        s = s.lstrip('"').lstrip().rstrip('"')
    return s.startswith('#')


def _is_comment_or_blank_row(line: str, required_col_count: int = 4) -> bool:
    """True for comment or blank lines after headers, but False for data rows starting with '#'.

    Data rows with an employee ID starting with '#' (e.g. '#EMP001' or '"#EMP001"')
    have multiple columns matching the CSV table schema. Genuine comments have fewer
    columns than the required schema.
    """
    s = line.strip()
    if not s:
        return True
    if not (s.startswith('#') or (s.startswith('"') and s.lstrip('"').lstrip().startswith('#'))):
        return False
    try:
        import csv as _csv

        row = next(_csv.reader([line]))
        return len(row) < required_col_count
    except Exception:
        return True


def parse_and_calculate_payroll(
    filepath: str, *, company_id=None, warnings: list[str] | None = None
) -> tuple[list[dict], list[str]]:
    """Parse a CSV or Excel file and calculate payroll for each row.

    Returns:
        (employees_data, row_errors) where employees_data is a list of dicts
        with calculated payroll fields, and row_errors is a list of error strings.

    When ``company_id`` is supplied, an unreadable ``start_date`` for an
    existing saved employee is ignored in favour of the saved start date and
    reported through the optional non-blocking ``warnings`` collector.  An
    unreadable date for a new/unknown employee stays a blocking row error and
    asks for ``YYYY-MM-DD`` instead of guessing day/month order.

    Unrecognised columns that hold any non-zero amount block the file (bonuses
    and other extra pay belong in the monthly worksheet).  Unrecognised columns
    holding only text, blanks or zeros are accepted and named in ``warnings``.
    Row-number columns such as ``No``, ``S/N`` and ``#`` are never money.
    """
    from payroll_engine.services.start_date_eligibility import coerce_start_date

    employees_data = []
    row_errors = []
    if warnings is None:
        warnings = []

    # Detect file type
    ext = os.path.splitext(filepath)[1].lower()
    is_excel = ext in ('.xlsx', '.xls')

    required = ['employee_id', 'name', 'basic_salary', 'allowances']
    if is_excel:
        from payroll_engine.excel_import import parse_salary, read_xlsx_table

        raw_headers, data_rows = read_xlsx_table(filepath)
        if not data_rows:
            raise ValueError('Excel file is empty or has no data')
        header_specs = _build_column_specs(raw_headers, is_excel=True)
        available = {spec['mapped_field'] for spec in header_specs if spec['can_read']}
        missing = [col for col in required if col not in available]
        if missing:
            raise ValueError(f'Missing required columns: {", ".join(missing)}')
    else:
        import csv as csv_module

        # utf-8-sig: the shipped template and Excel round-trips carry a BOM;
        # plain utf-8 would leave \ufeff fused into the first header key.
        with open(filepath, newline='', encoding='utf-8-sig') as f_handle:
            # Skip leading template comments and blank lines before the header row,
            # but preserve data rows whose employee_id begins with '#'.
            csv_lines = []
            header_found = False
            for line in f_handle:
                if not header_found:
                    if _template_comment_or_blank(line) and not _looks_like_payroll_header(line):
                        continue
                    header_found = True
                    csv_lines.append(line)
                elif not _is_comment_or_blank_row(line, len(required)):
                    csv_lines.append(line)

        csv_reader = csv_module.reader(csv_lines)
        try:
            raw_headers = next(csv_reader)
        except StopIteration:
            raise ValueError('CSV file is empty or has no headers') from None
        if not raw_headers:
            raise ValueError('CSV file is empty or has no headers')
        header_specs = _build_column_specs(raw_headers, is_excel=False)
        available = {spec['mapped_field'] for spec in header_specs if spec['can_read']}
        missing = [col for col in required if col not in available]
        if missing:
            raise ValueError(f'Missing required columns: {", ".join(missing)}')
        data_rows = list(csv_reader)

    _check_employee_id_column_conflicts(header_specs, data_rows)
    primary_by_field = _assign_column_roles(header_specs)
    all_specs = header_specs + _extra_column_specs(len(header_specs), data_rows)
    # Only unknown columns and duplicates of pay fields may block the upload.
    # Aliases/duplicates of non-pay fields are ignored with a warning.
    scan_specs = [
        spec
        for spec in all_specs
        if spec['role'] == 'unknown' or (spec['role'] == 'duplicate' and spec['primary']['mapped_field'] in _PAY_FIELDS)
    ]
    unknown_columns = [spec for spec in all_specs if spec['role'] == 'unknown']
    unread_columns = [spec for spec in all_specs if spec['role'] == 'unread']
    offending_unknown_columns: dict[int, dict] = {}
    offending_duplicates: dict[tuple[int, int], tuple[dict, dict]] = {}

    for row_idx, original_row in enumerate(data_rows, start=2):
        for spec in scan_specs:
            index = spec['position'] - 1
            value = original_row[index] if index < len(original_row) else None
            if not _holds_nonzero_number(value):
                continue
            if spec['role'] == 'duplicate':
                primary = spec['primary']
                offending_duplicates[(primary['position'], spec['position'])] = (primary, spec)
            else:
                offending_unknown_columns[spec['position']] = spec
        row = {}
        for field, primary in primary_by_field.items():
            index = primary['position'] - 1
            if index < len(original_row):
                row[field] = original_row[index]
            else:
                row[field] = '' if is_excel else None
        if all(_is_blank_cell(value) for value in row.values()):
            # A row may still carry notes in an unknown/extra column; do not
            # turn it into a blank employee.
            continue
        raw_employee_code = row.get('employee_id', '')
        employee_code = '' if _is_blank_cell(raw_employee_code) else str(raw_employee_code).strip()
        if not employee_code:
            row_errors.append(f'Row {row_idx}: employee_id is required; blank employee IDs are not accepted.')
            continue
        try:
            if is_excel:
                basic_raw = row.get('basic_salary', 0) or 0
                allow_raw = row.get('allowances', 0) or 0
                basic = float(parse_salary(basic_raw))
                allow = float(parse_salary(allow_raw))
            else:
                basic_raw = row.get('basic_salary', '0') or '0'
                allow_raw = row.get('allowances', '0') or '0'
                basic = float(basic_raw)
                allow = float(allow_raw)
            if not (math.isfinite(basic) and math.isfinite(allow)):
                raise ValueError('NaN or Infinity')
        except (ValueError, TypeError):
            row_errors.append(
                f'Row {row_idx}: invalid numeric value '
                f"(basic_salary='{row.get('basic_salary', '')}', "
                f"allowances='{row.get('allowances', '')}')"
            )
            continue
        result = calculate_payroll(basic, allow)
        tax_bd = calculate_tax_breakdown(result['taxable'])
        raw_start_date = row.get('start_date')
        if isinstance(raw_start_date, datetime):
            start_date_value = raw_start_date.date().isoformat()
        elif isinstance(raw_start_date, date):
            start_date_value = raw_start_date.isoformat()
        else:
            start_date_text = str(raw_start_date or '').strip()
            if not start_date_text:
                start_date_value = ''
            else:
                try:
                    parsed_start = coerce_start_date(start_date_text)
                except ValueError:
                    saved_employee = None
                    if company_id is not None and employee_code:
                        from payroll_engine.models import Employee

                        saved_employee = Employee.query.filter_by(
                            company_id=company_id,
                            employee_id=employee_code,
                            is_deleted=False,
                        ).first()
                    if saved_employee is None:
                        row_errors.append(
                            f'Row {row_idx}: unreadable start_date {start_date_text!r} for '
                            f'{employee_code or "employee"}; use YYYY-MM-DD (for example 2024-01-15).'
                        )
                        continue
                    try:
                        saved_start = coerce_start_date(saved_employee.start_date)
                    except ValueError:
                        saved_start = None
                    start_date_value = saved_start.isoformat() if saved_start is not None else ''
                    warnings.append(
                        f'Row {row_idx}: unreadable start_date {start_date_text!r} for '
                        f'{employee_code} was ignored; the saved employee start date '
                        f'{start_date_value or "(blank)"} was used instead. '
                        'Use YYYY-MM-DD for dates in the file.'
                    )
                else:
                    start_date_value = parsed_start.isoformat() if parsed_start is not None else ''
        employees_data.append(
            {
                'id': employee_code,
                'name': str(row.get('name', '')).strip(),
                'phone': str(row.get('phone', '')).strip(),
                'department': str(row.get('department', '')).strip(),
                'position': str(row.get('position', '')).strip(),
                'start_date': start_date_value,
                'basic': basic,
                'allowances': allow,
                'gross': result['gross'],
                'taxable': result['taxable'],
                'tax': result['tax'],
                'pension_employee': result['pension_employee'],
                'pension_employer': result['pension_employer'],
                'net': result['net'],
                'bank_account': str(row.get('bank_account', '')).strip(),
                'bank': str(row.get('bank_or_telebirr', '')).strip(),
                'tin': str(row.get('tin', '')).strip(),
                'fayda_fin': str(row.get('fayda_fin', '')).strip(),
                'tax_breakdown': tax_bd,
            }
        )

    if company_id is not None and employees_data:
        from payroll_engine.models import Employee

        saved_by_code = {
            employee.employee_id: employee
            for employee in Employee.query.filter(
                Employee.company_id == company_id,
                Employee.employee_id.in_([row['id'] for row in employees_data]),
                Employee.is_deleted.is_(False),
            ).all()
        }
    else:
        saved_by_code = {}
    for row in employees_data:
        raw_bank_account = str(row.get('bank_account', '') or '').strip()
        raw_bank_or_telebirr = str(row.get('bank', '') or '').strip()
        file_bank = raw_bank_or_telebirr or raw_bank_account
        saved = saved_by_code.get(row['id'])
        if file_bank:
            row['bank'] = file_bank
            row['_bank_file_supplied'] = True
        elif saved is not None:
            row['bank'] = str(saved.bank_account or saved.bank_or_telebirr or '').strip()
            row['_bank_file_supplied'] = False
        else:
            row['bank'] = ''
            row['_bank_file_supplied'] = False

    if offending_unknown_columns or offending_duplicates:
        problems = []
        for primary, extra in offending_duplicates.values():
            problems.append(
                f'duplicate columns mapping to {primary["mapped_field"]}: '
                f'{_column_label(primary)} (column {primary["position"]}) and '
                f'{_column_label(extra)} (column {extra["position"]})'
            )
        if offending_unknown_columns:
            columns = ', '.join(_column_label(spec) for spec in offending_unknown_columns.values())
            problems.append(f'unrecognised columns with non-zero amounts: {columns}')
        raise UnrecognisedPayrollColumnError(
            'Cannot import file: ' + '; '.join(problems) + '. '
            'Bonuses and other extra pay must be entered in the monthly worksheet; '
            'remove or blank these columns before uploading.'
        )
    ignored_duplicates = [spec for spec in all_specs if spec['role'] == 'duplicate']
    if ignored_duplicates:
        details = []
        for spec in ignored_duplicates:
            primary = spec['primary']
            details.append(
                f'{_column_label(spec)} (column {spec["position"]}; '
                f'{_column_label(primary)} at column {primary["position"]} was used)'
            )
        warnings.append(
            'Duplicate column(s) ignored; extra column(s) not read: '
            + ', '.join(details)
            + '. Remove duplicated columns to avoid confusion.'
        )
    if unread_columns:
        columns = ', '.join(_column_label(spec) for spec in unread_columns)
        warnings.append(
            f'Column(s) not read: {columns}. These are non-pay fields; use the canonical header names to import them.'
        )
    if unknown_columns:
        columns = ', '.join(_column_label(spec) for spec in unknown_columns)
        warnings.append(
            f'Unrecognised column(s) ignored: {columns}. '
            'They contain only text, blanks or zeros; if any hold pay such as bonuses, '
            'enter it in the monthly worksheet.'
        )

    return employees_data, row_errors


def approved_leave_reasons(company_id: int, employee_codes, for_date=None) -> dict[str, set[str]]:
    """Return ``employee_code -> {approved sick/unpaid leave facts}`` in the pay month.

    Both CSV upload review and approval of an already-uploaded run use this so
    sick and unpaid leave get the same treatment and the same wording.
    """
    codes = {str(code).strip() for code in employee_codes if str(code).strip()}
    if not codes:
        return {}

    from payroll_engine.leave import LeaveType
    from payroll_engine.models import Employee, Leave
    from payroll_engine.services.start_date_eligibility import month_end

    payroll_date = for_date or date.today()
    month_start = payroll_date.replace(day=1)
    pay_month_end = month_end(payroll_date)
    employees = Employee.query.filter(
        Employee.company_id == company_id,
        Employee.employee_id.in_(codes),
        Employee.is_deleted.is_(False),
    ).all()
    if not employees:
        return {}
    employees_by_id = {employee.id: employee for employee in employees}
    facts_by_type = {LeaveType.SICK: 'approved sick leave', LeaveType.UNPAID: 'approved unpaid leave'}
    leaves = Leave.query.filter(
        Leave.company_id == company_id,
        Leave.employee_id.in_(employees_by_id),
        Leave.leave_type.in_(list(facts_by_type)),
        Leave.status == 'approved',
        Leave.start_date <= pay_month_end,
        Leave.end_date >= month_start,
    ).all()
    reasons: dict[str, set[str]] = {}
    for leave in leaves:
        if max(leave.start_date, month_start) <= min(leave.end_date, pay_month_end):
            code = employees_by_id[leave.employee_id].employee_id
            reasons.setdefault(code, set()).add(facts_by_type[leave.leave_type])
    return reasons


def worksheet_fact_reasons(company_id: int, employee_codes, for_date=None) -> dict[str, set[str]]:
    """Return ``employee_code -> {monthly-worksheet facts}`` for the pay month.

    'Use Last Payroll' (and any simple review) cannot include facts the
    monthly worksheet owns: a saved worksheet bonus, saved absence days
    (paid as additional unpaid days), or overtime entries dated inside the
    pay month. Zero values never count — only facts that would change pay.
    Preview, validate and approval all use this so the same facts get the
    same treatment and wording everywhere.
    """
    codes = {str(code).strip() for code in employee_codes if str(code).strip()}
    if not codes:
        return {}

    from payroll_engine.models import Employee, OvertimeEntry, SpreadsheetInput
    from payroll_engine.services.start_date_eligibility import month_end

    payroll_date = for_date or date.today()
    month_start = payroll_date.replace(day=1)
    pay_month_end = month_end(payroll_date)
    employees = Employee.query.filter(
        Employee.company_id == company_id,
        Employee.employee_id.in_(codes),
        Employee.is_deleted.is_(False),
    ).all()
    if not employees:
        return {}
    employees_by_id = {employee.id: employee for employee in employees}

    reasons: dict[str, set[str]] = {}
    saved_inputs = SpreadsheetInput.query.filter(
        SpreadsheetInput.company_id == company_id,
        SpreadsheetInput.employee_id.in_(employees_by_id),
        SpreadsheetInput.period_start == month_start,
    ).all()
    for saved in saved_inputs:
        employee = employees_by_id.get(saved.employee_id)
        if employee is None:
            continue
        if (saved.bonus or 0) > 0:
            reasons.setdefault(employee.employee_id, set()).add('a saved worksheet bonus')
        if (saved.absence_days or 0) > 0:
            reasons.setdefault(employee.employee_id, set()).add('saved worksheet absence days (additional unpaid days)')

    overtime_entries = OvertimeEntry.query.filter(
        OvertimeEntry.company_id == company_id,
        OvertimeEntry.employee_id.in_(employees_by_id),
        OvertimeEntry.date >= month_start,
        OvertimeEntry.date <= pay_month_end,
    ).all()
    for entry in overtime_entries:
        employee = employees_by_id.get(entry.employee_id)
        if employee is not None and (entry.hours or 0) > 0:
            reasons.setdefault(employee.employee_id, set()).add('overtime entered for this month')
    return reasons


def csv_review_unsupported_reason(company_id: int, employees_data: list[dict], for_date=None) -> str | None:
    """Explain when the simple CSV review cannot include existing payroll facts."""
    if not employees_data:
        return None

    from sqlalchemy import or_

    from payroll_engine.models import Employee, EmployeeDeduction
    from payroll_engine.models_payroll_elements import (
        PayItemClassification,
        PayItemType,
        PayrollItemAssignment,
    )

    payroll_date = for_date or date.today()
    employee_codes = {str(row.get('id', '')).strip() for row in employees_data}
    employees = Employee.query.filter(
        Employee.company_id == company_id,
        Employee.employee_id.in_(employee_codes),
        Employee.is_deleted.is_(False),
    ).all()
    employees_by_id = {employee.id: employee for employee in employees}
    if not employees_by_id:
        return None

    unsupported: dict[int, set[str]] = {}
    employee_ids = set(employees_by_id)
    legacy_deductions = EmployeeDeduction.query.filter(
        EmployeeDeduction.company_id == company_id,
        EmployeeDeduction.employee_id.in_(employee_ids),
        EmployeeDeduction.is_active.is_(True),
    ).all()
    for deduction in legacy_deductions:
        if deduction.tracking_mode == 'date_bounded' and deduction.end_date and deduction.end_date < payroll_date:
            continue
        if (
            deduction.tracking_mode == 'declining'
            and deduction.remaining_balance is not None
            and deduction.remaining_balance <= 0
        ):
            continue
        unsupported.setdefault(deduction.employee_id, set()).add('active deductions')

    assignment_deductions = (
        PayrollItemAssignment.query.join(PayItemType, PayrollItemAssignment.pay_item_type_id == PayItemType.id)
        .filter(
            PayrollItemAssignment.company_id == company_id,
            PayrollItemAssignment.employee_id.in_(employee_ids),
            PayrollItemAssignment.is_active.is_(True),
            PayItemType.classification == PayItemClassification.DEDUCTION,
            or_(
                PayrollItemAssignment.effective_date.is_(None),
                PayrollItemAssignment.effective_date <= payroll_date,
            ),
            or_(PayrollItemAssignment.end_date.is_(None), PayrollItemAssignment.end_date >= payroll_date),
        )
        .all()
    )
    for assignment in assignment_deductions:
        if (
            assignment.tracking_mode == 'declining'
            and assignment.remaining_balance is not None
            and (assignment.remaining_balance <= 0)
        ):
            continue
        unsupported.setdefault(assignment.employee_id, set()).add('active deductions')

    for code, facts in approved_leave_reasons(company_id, employee_codes, payroll_date).items():
        employee = next(row for row in employees if row.employee_id == code)
        unsupported.setdefault(employee.id, set()).update(facts)

    if not unsupported:
        return None
    employee = min((employees_by_id[employee_id] for employee_id in unsupported), key=lambda row: row.employee_id)
    facts = ' and '.join(sorted(unsupported[employee.id]))
    return (
        f'CSV payroll review does not include {facts} for {employee.employee_id}. '
        'Use the monthly worksheet review instead; no CSV payroll draft was created.'
    )


def check_csv_row_limit(employees_data: list, max_rows: int = 5000) -> str | None:
    """Return an error message if row limit is exceeded, else None."""
    if len(employees_data) > max_rows:
        return f'CSV contains {len(employees_data)} employees — maximum allowed is {max_rows}.'
    return None


def build_period_string(ref_date=None) -> str:
    """Build an Ethiopian period string 'YYYY-MM' from a Gregorian date."""
    from payroll_engine.ethiopian_calendar import gregorian_to_ethiopian

    ref_date = ref_date or date.today()
    eth_year, eth_month, _ = gregorian_to_ethiopian(ref_date)
    return f'{eth_year}-{eth_month:02d}'


def get_previous_payslips(company_id: int):
    """Fetch previous month's payslip data for salary comparison."""
    from payroll_engine.models import PayrollRun

    previous_payslips = {}
    last_run = (
        PayrollRun.query.filter_by(company_id=company_id, status='completed')
        .order_by(PayrollRun.run_date.desc())
        .first()
    )
    if last_run:
        for p in last_run.payslips:
            emp = p.employee
            previous_payslips[emp.employee_id] = {
                'basic': emp.basic_salary,
                'allowances': emp.allowances,
            }
    return previous_payslips


def check_duplicate_period(company_id: int, period: str) -> tuple[str, str] | None:
    """Check if a payroll run already exists for this period.

    Returns (status_message, redirect) tuple or None if no conflict.
    """
    from payroll_engine.ethiopian_calendar import get_ethiopian_month_name
    from payroll_engine.models import PayrollRun

    existing = (
        PayrollRun.query.filter_by(company_id=company_id, period=period)
        .filter(PayrollRun.status.notin_(['failed', 'rejected']))
        .first()
    )
    if existing:
        eth_parts = period.split('-')
        month_name = get_ethiopian_month_name(int(eth_parts[1]), 'en')
        if existing.status == 'locked':
            return (
                f'{month_name} {eth_parts[0]} is locked (#{existing.reference}). Ask the owner to unlock it first.',
                'locked',
            )
        return (
            f'A payroll run for {month_name} {eth_parts[0]} already exists '
            f'(#{existing.reference}, status: {existing.status}). '
            f'Delete or reject it first to reprocess.',
            'duplicate',
        )
    return None


def create_payroll_run(company_id: int, employees_data: list, validation_results: list) -> dict:
    """Create a complete payroll run with draft and validation results.

    Wraps all DB writes in a transaction so a partial failure rolls back cleanly.

    Returns dict with keys: run_id, employees_data, totals.
    """
    from payroll_engine import db
    from payroll_engine.models import PayrollDraft, PayrollRun, PayrollValidationResult
    from payroll_engine.services.start_date_eligibility import month_end, no_eligible_message, partition_rows

    employees_data, excluded = partition_rows(employees_data, company_id, month_end(date.today()))
    if not employees_data:
        raise ValueError(no_eligible_message(excluded))

    try:
        run = PayrollRun(
            company_id=company_id,
            run_date=date.today(),
            status='review',
        )
        run.generate_period()
        db.session.add(run)
        db.session.flush()
        run.generate_reference()

        for vr in validation_results:
            db_vr = PayrollValidationResult(
                payroll_run_id=run.id,
                rule_code=vr.rule_code,
                severity=vr.severity,
                message=vr.message,
                details_json=vr.details,
            )
            db.session.add(db_vr)

        draft = PayrollDraft(
            payroll_run_id=run.id,
            company_id=company_id,
            employee_data=employees_data,
        )
        db.session.add(draft)
        db.session.commit()
    except Exception:
        db.session.rollback()
        raise

    total_gross = sum(e['gross'] for e in employees_data)
    total_tax = sum(e['tax'] for e in employees_data)
    total_net = sum(e['net'] for e in employees_data)

    return {
        'run_id': run.id,
        'employees_data': employees_data,
        'excluded_employees': excluded,
        'validation_results': validation_results,
        'total_gross': total_gross,
        'total_tax': total_tax,
        'total_net': total_net,
    }
