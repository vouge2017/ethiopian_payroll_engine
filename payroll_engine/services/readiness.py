"""Readiness and bank input helpers for Coding Pass 3.

Provides:
- Bank provider choices with metadata for dropdowns
- Account formatting and validation using bank_file.ACCOUNT_PATTERNS
- Readiness counts for Dashboard and Prepare Payroll
- Legacy value compatibility (bank_account, bank_or_telebirr, synthetic placeholders)
"""

import copy
import re
from types import SimpleNamespace
from typing import Any

from payroll_engine.bank_file import ACCOUNT_PATTERNS, validate_account_number
from payroll_engine.billing import employee_cap_status
from payroll_engine.models import Company, Employee

# ---------------------------------------------------------------------------
# Bank Provider Choices (for dropdowns)
# ---------------------------------------------------------------------------

# Only providers backed by bank_file.ACCOUNT_PATTERNS are selectable. Values
# such as coop_oromia/hibret do not have account rules and are omitted rather
# than inventing validation patterns.
BANK_PROVIDER_ORDER = [
    'cbe',
    'dashen',
    'awash',
    'boa',
    'wegagen',
    'nib',
    'bunna',
    'zemen',
    'lion',
    'telebirr',
    'mpesa',
]

MOBILE_WALLET_PROVIDERS = ('telebirr', 'mpesa')


def get_bank_provider_choices() -> list[dict[str, Any]]:
    """Return ordered provider choices for dropdowns.

    Each choice has: key, name, description, example, is_telebirr (bool).
    """
    choices = []
    for key in BANK_PROVIDER_ORDER:
        info = ACCOUNT_PATTERNS.get(key)
        if not info:
            continue
        choices.append(
            {
                'key': key,
                'name': info['name'],
                'description': info['description'],
                'example': info['example'],
                'is_telebirr': key in MOBILE_WALLET_PROVIDERS,
            }
        )
    return choices


def get_all_provider_keys() -> list[str]:
    """All known provider keys backed by bank_file account rules."""
    keys = [key for key in BANK_PROVIDER_ORDER if key in ACCOUNT_PATTERNS]
    keys.extend(key for key in ACCOUNT_PATTERNS if key not in keys)
    return keys


# ---------------------------------------------------------------------------
# Account Formatting & Validation
# ---------------------------------------------------------------------------


def format_bank_account(provider_key: str, account_value: str) -> str:
    """Format provider + account/phone into 'channel:account' for storage.

    - Bank providers: 'cbe:1000123456789'
    - Telebirr/M-Pesa: 'telebirr:912345678' (normalised without leading 0)
    """
    provider_key = str(provider_key or '').strip().lower()
    account_value = str(account_value or '').strip()

    if not provider_key or not account_value:
        return ''

    if provider_key in MOBILE_WALLET_PROVIDERS:
        account_value = re.sub(r'^0', '', account_value)

    return f'{provider_key}:{account_value}'


def parse_stored_bank(stored: str | None) -> tuple[str | None, str | None]:
    """Parse stored 'channel:account' into (provider_key, account).

    A bare account without a channel is only inferred as Telebirr when it
    matches the unambiguous 09xxxxxxxx form (matching bank_file's
    normalise_payment_account). Other bare values are returned with no
    channel so callers surface them as needing an explicit provider.
    """
    if not stored or not isinstance(stored, str):
        return None, None
    stored = stored.strip()
    if not stored:
        return None, None
    if ':' not in stored:
        if re.match(r'^09\d{8}$', stored):
            return 'telebirr', re.sub(r'^0', '', stored)
        return None, stored
    channel, _, number = stored.partition(':')
    channel = channel.strip().lower()
    number = number.strip()
    return (channel or None), (number or None)


def validate_bank_input(provider_key: str, account_value: str) -> tuple[bool, str | None]:
    """Validate provider + account/phone at entry/edit time.

    Returns (is_valid, error_message). Every supported provider, including
    Telebirr and M-Pesa, is validated through bank_file.ACCOUNT_PATTERNS.
    """
    provider_key = str(provider_key or '').strip().lower()
    account_value = str(account_value or '').strip()

    if not provider_key:
        return False, 'Please select a bank or payment provider.'
    if provider_key not in ACCOUNT_PATTERNS:
        return False, f'Unknown provider: {provider_key}'
    if not account_value:
        return False, 'Account number or phone number is required.'

    is_valid, error = validate_account_number(account_value, provider_key)
    if not is_valid and provider_key == 'telebirr':
        return (
            False,
            'Invalid Telebirr phone number. Enter 9 digits starting with 9 or 7 (e.g., 912345678).',
        )
    return is_valid, error


def is_valid_bank_format(stored: str | None) -> bool:
    """Check if a stored bank value has valid 'channel:account' format."""
    if not stored or not isinstance(stored, str):
        return False
    channel, number = parse_stored_bank(stored)
    if not channel or not number or channel not in ACCOUNT_PATTERNS:
        return False
    is_valid, _error = validate_account_number(number, channel)
    return bool(is_valid)


def employee_bank_value(emp: Any) -> str:
    """Return the stored bank/payment value for an employee.

    Prefers bank_account but falls back to legacy bank_or_telebirr, ignoring
    blank/whitespace-only values.
    """
    for attr in ('bank_account', 'bank_or_telebirr'):
        value = getattr(emp, attr, None)
        if value is not None:
            cleaned = str(value).strip()
            if cleaned:
                return cleaned
    return ''


# ---------------------------------------------------------------------------
# Readiness Counts (Dashboard & Prepare Payroll)
# ---------------------------------------------------------------------------


def get_readiness_counts(company_id: int) -> dict[str, int]:
    """Count employees missing TIN, missing bank, invalid bank format.

    Returns dict with keys: missing_tin, missing_bank, invalid_bank_format, total_employees
    """
    employees = Employee.query.filter_by(company_id=company_id, is_deleted=False).all()

    missing_tin = 0
    missing_bank = 0
    invalid_bank_format = 0

    for emp in employees:
        tin = getattr(emp, 'tin', None)
        if not str(tin or '').strip():
            missing_tin += 1

        bank_val = employee_bank_value(emp)
        if not bank_val:
            missing_bank += 1
        elif not is_valid_bank_format(bank_val):
            invalid_bank_format += 1

    return {
        'missing_tin': missing_tin,
        'missing_bank': missing_bank,
        'invalid_bank_format': invalid_bank_format,
        'total_employees': len(employees),
    }


def get_employee_plan_status(company: Company | None) -> dict[str, Any]:
    """Return employee cap status for readiness cards."""
    if not company:
        return {'plan_name': 'Unknown', 'used': 0, 'max': 0, 'allowed': True}
    status = employee_cap_status(company)
    return {
        'plan_name': status['plan_name'],
        'used': status['used'],
        'max': status['max'],
        'allowed': status['allowed'],
    }


def get_incomplete_employees(company_id: int) -> list[Employee]:
    """Return employees missing TIN or bank details (for Bulk Fix page)."""
    employees = (
        Employee.query.filter_by(company_id=company_id, is_deleted=False).order_by(Employee.id).all()
    )
    incomplete = []
    for emp in employees:
        tin = getattr(emp, 'tin', None)
        missing_tin = not str(tin or '').strip()
        bank_val = employee_bank_value(emp)
        missing_bank = not bank_val
        invalid_bank = bool(bank_val) and not is_valid_bank_format(bank_val)
        if missing_tin or missing_bank or invalid_bank:
            incomplete.append(emp)
    return incomplete


# ---------------------------------------------------------------------------
# Grouped Review Alerts
# ---------------------------------------------------------------------------

RULE_CODE_ALIASES = {
    'MISSING_BANK': 'MISSING_BANK_ACCOUNT',
}

VALIDATION_RULE_TITLES = {
    'EMPTY_DATA': 'Empty payroll data',
    'DUPLICATE_ID': 'Duplicate employee ID',
    'DUPLICATE_EMPLOYEE': 'Duplicate employee',
    'NEGATIVE_NET_PAY': 'Negative net pay',
    'MISSING_BANK_ACCOUNT': 'Missing bank account',
    'MISSING_TIN': 'Missing TIN',
    'SALTYPO_ABSOLUTE': 'Unusually high salary',
    'SALTYPO_RELATIVE': 'Large salary change',
    'SALARY_CHANGE_30PCT': 'Large salary change',
    'PAYROLL_VARIANCE': 'Large payroll variance',
    'PENDING_UNPAID_LEAVE': 'Pending unpaid leave',
    'PENSION_MISMATCH': 'Pension mismatch',
    'TAX_EXCEEDS_GROSS': 'Tax exceeds gross',
    'TAX_ON_ZERO': 'Tax on zero salary',
    'TIN_FORMAT': 'TIN format warning',
    'MISSING_FAYDA_FIN': 'Missing Fayda FIN',
    'CASH_COMPLIANCE': 'Cash payment limit',
    'DEDUCTION_LOW_BALANCE': 'Deduction low balance',
    'COURT_ORDER_EXCEEDS_CAP': 'Court order exceeds cap',
    'COURT_ORDER_ABOVE_STANDARD': 'Court order above standard',
    'DEDUCTIONS_EXCEED_NET': 'Deductions exceed net pay',
}


def canonical_rule_code(code: str | None) -> str:
    """Normalize a rule code and apply known aliases."""
    raw = str(code or '').strip().upper()
    if not raw:
        return 'UNKNOWN'
    return RULE_CODE_ALIASES.get(raw, raw)


def _issue_level(issue: Any) -> str:
    """Normalized level used for grouping/display of exception issues."""
    severity = str(getattr(issue, 'severity', '') or '').strip().lower()
    if bool(getattr(issue, 'blocking', False)) or severity in ('critical', 'block'):
        return 'blocking'
    return 'review'


def _finding_level(finding: Any) -> str:
    """Normalized level used for grouping/display of validation findings."""
    severity = str(getattr(finding, 'severity', '') or '').strip().upper()
    return 'blocking' if severity == 'BLOCK' else 'review'


def _row_entry(row: dict) -> dict[str, Any]:
    ref = row.get('id')
    ref = '' if ref is None else str(ref)
    return {
        'id': ref,
        'name': str(row.get('name') or ''),
        'employee_id': ref,
        'employee_pk': row.get('employee_pk'),
    }


def _make_validation_issue(finding: Any, code: str, blocking: bool) -> SimpleNamespace:
    raw_severity = str(getattr(finding, 'severity', '') or '').strip().lower()
    message = str(getattr(finding, 'message', '') or '')
    hint = str(getattr(finding, 'hint', '') or '')
    title = VALIDATION_RULE_TITLES.get(code) or code.replace('_', ' ').title()
    return SimpleNamespace(
        code=code,
        title=title,
        description=message,
        severity=raw_severity or ('block' if blocking else 'review'),
        blocking=blocking,
        employee_id=getattr(finding, 'employee_id', None),
        employee_name=str(getattr(finding, 'employee_name', '') or ''),
        action_required=hint or 'Fix the data and recalculate.',
        impact=None,
        cause=None,
        recommendation=hint or None,
        action_url=None,
    )


def group_review_issues(
    sorted_issues: list,
    validation_results: list,
    worksheet_rows: list | None = None,
    include_overridden: bool = False,
) -> dict[str, dict]:
    """Group repeated review alerts by canonical rule code and severity level.

    Returns an ordered dict mapping '<CODE>:<blocking|review>' to:
        {
            'issue': display issue with .title/.description/.blocking/...,
            'employees': deduplicated [{id, name, employee_id, employee_pk}],
            'count': unique affected employee count (or merged item count when
                     the alert is global),
            'findings': preserved raw validation messages/details for the group,
        }

    Persisted PayrollValidationResult rows normally lack employee_name/hint
    and have employee_id=None, so employees are resolved from worksheet rows by
    id/primary key or by matching known employee names in the saved message.
    Exception issues and validation findings for the same canonical rule merge
    into one group (MISSING_BANK aliases to MISSING_BANK_ACCOUNT), with blocking
    severity winning when both occur.
    """
    issues = list(sorted_issues or [])
    findings = list(validation_results or [])
    rows = [row for row in (worksheet_rows or []) if isinstance(row, dict)]

    rows_by_ref: dict[str, dict] = {}
    rows_by_pk: dict[str, dict] = {}
    rows_by_name: dict[str, dict] = {}
    for row in rows:
        ref = row.get('id')
        if ref not in (None, ''):
            rows_by_ref[str(ref)] = row
        pk = row.get('employee_pk')
        if pk is not None:
            rows_by_pk[str(pk)] = row
        name = str(row.get('name') or '').strip()
        if name:
            rows_by_name[name.casefold()] = row

    known_by_name: dict[str, dict[str, Any]] = {}
    known_by_ref: dict[str, dict[str, Any]] = {}

    def remember(entry: dict[str, Any] | None) -> None:
        if not entry:
            return
        name = (entry.get('name') or '').strip()
        if name:
            known_by_name.setdefault(name.casefold(), entry)
        for key in ('id', 'employee_id'):
            ref = entry.get(key)
            if ref not in (None, ''):
                known_by_ref.setdefault(str(ref), entry)

    def resolve_issue_employee(issue: Any) -> dict[str, Any] | None:
        raw_id = getattr(issue, 'employee_id', None)
        raw_id_text = '' if raw_id in (None, '') else str(raw_id)
        raw_name = str(getattr(issue, 'employee_name', '') or '').strip()

        row = None
        if raw_id_text:
            row = rows_by_ref.get(raw_id_text) or rows_by_pk.get(raw_id_text)
        if row is None and raw_name:
            row = rows_by_name.get(raw_name.casefold())
        if row is not None:
            entry = _row_entry(row)
            if not entry['name'] and raw_name:
                entry['name'] = raw_name
            display_id = getattr(issue, 'employee_id_display', None)
            if display_id not in (None, '') and not entry['employee_id']:
                entry['employee_id'] = str(display_id)
            return entry
        if raw_name:
            known = known_by_name.get(raw_name.casefold())
            if known:
                return dict(known)
        if not raw_id_text and not raw_name:
            return None
        display_id = getattr(issue, 'employee_id_display', None)
        if display_id in (None, ''):
            display_id = raw_id
        return {
            'id': raw_id_text,
            'name': raw_name,
            'employee_id': '' if display_id in (None, '') else str(display_id),
            'employee_pk': None,
        }

    def resolve_finding_employee(finding: Any) -> dict[str, Any] | None:
        raw_id = getattr(finding, 'employee_id', None)
        raw_id_text = '' if raw_id in (None, '') else str(raw_id)
        raw_name = str(getattr(finding, 'employee_name', '') or '').strip()

        row = None
        if raw_id_text:
            row = rows_by_ref.get(raw_id_text) or rows_by_pk.get(raw_id_text)
        if row is None and raw_name:
            row = rows_by_name.get(raw_name.casefold())
        if row is not None:
            entry = _row_entry(row)
            if not entry['name'] and raw_name:
                entry['name'] = raw_name
            return entry
        if raw_name:
            known = known_by_name.get(raw_name.casefold())
            if known:
                return dict(known)
        if raw_id_text:
            known = known_by_ref.get(raw_id_text)
            if known:
                return dict(known)

        message = str(getattr(finding, 'message', '') or '')
        if message:
            folded_message = message.casefold()
            name_matches = [
                (len(name_key), _row_entry(row))
                for name_key, row in rows_by_name.items()
                if name_key and name_key in folded_message
            ]
            if name_matches:
                name_matches.sort(key=lambda pair: pair[0], reverse=True)
                return name_matches[0][1]
            known_matches = [
                (len(name_key), dict(entry))
                for name_key, entry in known_by_name.items()
                if name_key and name_key in folded_message
            ]
            if known_matches:
                known_matches.sort(key=lambda pair: pair[0], reverse=True)
                return known_matches[0][1]

        if not raw_id_text and not raw_name:
            return None
        return {
            'id': raw_id_text,
            'name': raw_name,
            'employee_id': raw_id_text,
            'employee_pk': None,
        }

    groups: dict[str, dict[str, Any]] = {}

    def group_for(code: str) -> dict[str, Any]:
        group = groups.get(code)
        if group is None:
            group = {
                'issue': None,
                'employees': [],
                'findings': [],
                'item_count': 0,
                'blocking': False,
            }
            groups[code] = group
        return group

    def add_employee(group: dict[str, Any], entry: dict[str, Any] | None) -> None:
        if not entry:
            return
        ref = str(entry.get('id') or entry.get('employee_id') or '')
        name = str(entry.get('name') or '').strip()
        if not ref and not name:
            return
        for existing in group['employees']:
            existing_refs = {
                str(value)
                for value in (existing.get('id'), existing.get('employee_id'))
                if value not in (None, '')
            }
            if ref and ref in existing_refs:
                return
            if (
                name
                and name.casefold() == str(existing.get('name') or '').strip().casefold()
                and (not ref or not existing.get('id'))
            ):
                return
        group['employees'].append(entry)

    for issue in issues:
        code = canonical_rule_code(getattr(issue, 'code', ''))
        level = _issue_level(issue)
        group = group_for(code)
        if level == 'blocking':
            group['blocking'] = True
        if group['issue'] is None:
            # Canonicalize the code for display
            group['issue'] = SimpleNamespace(**vars(issue))
            group['issue'].code = code
        group['item_count'] += 1
        entry = resolve_issue_employee(issue)
        remember(entry)
        add_employee(group, entry)

    for finding in findings:
        severity = str(getattr(finding, 'severity', '') or '').strip().upper()
        if not severity or severity == 'HINT':
            continue
        overridden = bool(getattr(finding, 'overridden', False))
        if overridden and not include_overridden:
            continue
        code = canonical_rule_code(getattr(finding, 'rule_code', ''))
        level = _finding_level(finding)
        group = group_for(code)
        if level == 'blocking':
            group['blocking'] = True
        if group['issue'] is None:
            group['issue'] = _make_validation_issue(finding, code, level == 'blocking')
        group['item_count'] += 1
        entry = resolve_finding_employee(finding)
        remember(entry)
        add_employee(group, entry)
        employee_name = (entry or {}).get('name') or str(getattr(finding, 'employee_name', '') or '')
        employee_id = (entry or {}).get('employee_id') or ''
        if not employee_id:
            finding_id = getattr(finding, 'employee_id', None)
            employee_id = '' if finding_id in (None, '') else str(finding_id)
        group['findings'].append(
            {
                'rule_code': str(getattr(finding, 'rule_code', '') or code),
                'message': str(getattr(finding, 'message', '') or ''),
                'severity': severity,
                'overridden': overridden,
                'employee_name': employee_name,
                'employee_id': employee_id,
                'hint': str(getattr(finding, 'hint', '') or ''),
            }
        )

    final: dict[str, dict[str, Any]] = {}
    for code, group in groups.items():
        issue = group['issue']
        if issue is None:
            continue
        blocking = group['blocking']
        if bool(getattr(issue, 'blocking', False)) != blocking:
            issue = copy.copy(issue)
            issue.blocking = blocking
        employees = group['employees']
        count = len(employees) if employees else group['item_count']
        key = f'{code}:{"blocking" if blocking else "review"}'
        final[key] = {
            'issue': issue,
            'employees': employees,
            'count': count,
            'findings': group['findings'],
        }

    ordered = sorted(
        final.items(),
        key=lambda item: (not bool(getattr(item[1]['issue'], 'blocking', False)), -item[1]['count'], item[0]),
    )
    return dict(ordered)
