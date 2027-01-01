"""
Excel Import Utility

Reads .xlsx files and returns data as list of dicts.
Supports common Ethiopian payroll spreadsheet formats.

Handles:
- Column header normalization (case-insensitive, strips spaces)
- Phone number normalization (Ethiopian format)
- Salary parsing (removes commas, ETB prefix)
- Empty row skipping
- Multiple sheet support
"""

import re
from decimal import Decimal, InvalidOperation

HEADER_ALIASES = {
    'emp_id': 'employee_id',
    'emp_code': 'employee_id',
    'staff_id': 'employee_id',
    'id': 'employee_id',
    'full_name': 'name',
    'employee_name': 'name',
    'first_name': 'name',
    'fname': 'name',
    'mobile': 'phone',
    'tel': 'phone',
    'telephone': 'phone',
    'mobile_number': 'phone',
    'phone_number': 'phone',
    'salary': 'basic_salary',
    'basic': 'basic_salary',
    'base_salary': 'basic_salary',
    'monthly_salary': 'basic_salary',
    'allowance': 'allowances',
    'total_allowance': 'allowances',
    'dept': 'department',
    'dep': 'department',
    'pos': 'position',
    'job_title': 'position',
    'designation': 'position',
    'bank': 'bank_account',
    'account': 'bank_account',
    'bank_account_number': 'bank_account',
    'account_no': 'bank_account',
    'tin_number': 'tin',
    'tax_id': 'tin',
    'tax_identification_number': 'tin',
}


def _normalise_xlsx_header_cell(value):
    if value is None:
        return '', ''
    original = str(value).strip()
    key = original.lower()
    key = re.sub(r'[^a-z0-9_]', '_', key)
    key = re.sub(r'_+', '_', key).strip('_')
    return original, key


def _xlsx_cell_value(value):
    if value is None:
        return ''
    # Keep non-integral floats (money cells like 8000.50) numeric for
    # parse_salary; make everything else — ints, integral floats such as 1E5 or
    # 8000.0 from numeric-typed ID/TIN/money columns — text, so IDs keep their
    # string form and VARCHAR columns never receive raw numerics.
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else value
    return str(value).strip()


def read_xlsx_table(file_path_or_bytes, sheet_name=None):
    """Read an Excel sheet as raw header labels and converted data rows.

    Returns ``(headers, rows)`` where headers are the stripped original header
    text (``''`` for blank header cells) and rows are lists of converted cell
    values. All-empty rows are skipped. This lets the payroll parser validate
    blank/duplicate/extra columns before collapsing headers into a dict.
    """
    import openpyxl

    wb = openpyxl.load_workbook(file_path_or_bytes, read_only=True, data_only=True)
    ws = wb[sheet_name] if sheet_name else wb.active

    rows = list(ws.iter_rows(values_only=True))
    if not rows:
        wb.close()
        return [], []

    headers = ['' if h is None else str(h).strip() for h in rows[0]]
    data_rows = []
    for row in rows[1:]:
        if not row or all(c is None or str(c).strip() == '' for c in row):
            continue
        data_rows.append([_xlsx_cell_value(cell) for cell in row])

    wb.close()
    return headers, data_rows


def read_xlsx(file_path_or_bytes, sheet_name=None, *, return_headers=False):
    """
    Read an Excel file and return rows as list of dicts.

    Args:
        file_path_or_bytes: file path (str) or file-like object
        sheet_name: specific sheet to read (default: first sheet)
        return_headers: when True, return ``(rows, headers)`` where headers maps
            each normalized column key to the header text as written in the file

    Returns:
        list of dicts with normalized column names as keys
    """
    display_headers, data_rows = read_xlsx_table(file_path_or_bytes, sheet_name=sheet_name)
    if not display_headers:
        return ([], {}) if return_headers else []

    # Normalize headers
    normalized_headers = []
    for original in display_headers:
        _original, key = _normalise_xlsx_header_cell(original)
        normalized_headers.append(HEADER_ALIASES.get(key, key))

    original_headers = {}
    for original, normalized in zip(display_headers, normalized_headers, strict=False):
        if normalized and original and normalized not in original_headers:
            original_headers[normalized] = original

    # Read data rows
    result = []
    for row in data_rows:
        row_dict = {}
        for i, val in enumerate(row):
            if i < len(normalized_headers) and normalized_headers[i]:
                row_dict[normalized_headers[i]] = val

        if any(v for v in row_dict.values()):
            result.append(row_dict)

    if return_headers:
        return result, original_headers
    return result


def parse_salary(value):
    """Parse supported money formats; reject malformed or non-finite amounts."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return Decimal('0')

    # Remove common prefixes/suffixes
    value = str(value).strip()
    value = value.replace('ETB', '').replace('etb', '').replace('Birr', '').replace('birr', '')
    value = value.replace(',', '').replace(' ', '').strip()

    try:
        amount = Decimal(value)
    except (InvalidOperation, ValueError):
        raise ValueError('Invalid numeric payroll amount.') from None
    if not amount.is_finite():
        raise ValueError('Invalid numeric payroll amount.')
    return amount


def normalize_phone(phone_str):
    """Normalize Ethiopian phone number."""
    if not phone_str:
        return None

    from payroll_engine.models import validate_ethiopian_phone

    is_valid, normalized, _error = validate_ethiopian_phone(str(phone_str))
    return normalized if is_valid else None


def detect_file_type(filename):
    """Detect if file is CSV or Excel based on extension."""
    ext = filename.lower().rsplit('.', 1)[-1] if '.' in filename else ''
    if ext in ('xlsx', 'xls'):
        return 'excel'
    elif ext == 'csv':
        return 'csv'
    return 'unknown'


def read_file(file_storage):
    """
    Read uploaded file (CSV or Excel) and return rows as list of dicts.

    Args:
        file_storage: Flask FileStorage object

    Returns:
        list of dicts
    """
    filename = file_storage.filename
    file_type = detect_file_type(filename)

    if file_type == 'excel':
        return read_xlsx(file_storage.stream)
    elif file_type == 'csv':
        import csv
        import io

        content = file_storage.read().decode('utf-8-sig')
        reader = csv.DictReader(io.StringIO(content))
        return [dict(row) for row in reader]
    else:
        raise ValueError(f'Unsupported file type: {filename}')
