# Supported Features — EthioPayroll Pilot Launch

**Branch:** `feat/pilot-launch-sprint`
**Status date:** Mon Dec 21 2026

## Supported for pilot customers (Levels 1–3)

### Registration & onboarding
- Register with Ethiopian phone (9 digits, 7/9 prefix) + password (8–128 chars, upper/lower/digit/symbol)
- Optional email; duplicate phone/email rejected
- Auto-login after registration; setup-profile required (first/middle name + company name)
- 30-day trial seeded; company catalog seeded on setup
- Skip setup available (leaves `must_complete_profile=True`, can complete later)

### Employee management
- Quick Start import: paste tab/comma-separated employee data (name, phone optional, salary) or upload CSV; max 500 employees; all-or-nothing unless skip-bad-rows
- Employee add/edit/deactivate/reactivate; overtime entry per employee; allowances and deductions (catalog-based)
- Invite employees (48-hour token); accept-invite public route
- Employee export (CSV)

### Payroll (monthly worksheet — primary pilot path)
- Spreadsheet editor: all employees in one editable table; overtime (day/night/holiday/rest-day-holiday), absences, advance, bonus
- Save & recalculate; review workspace; submit for owner approval
- Owner approval: password re-auth + confirm checkbox (+ MFA TOTP if enabled); idempotent; retry returns replay flag
- Payslip PDF download (per-employee and batch ZIP)
- Bank CSV export (CBE format supported)
- Payroll runs list; lock/unlock (owner); disburse; confirm-payment

### Reports
- ERCA tax report; pension report; yearly summary; bank file (CSV/XLSX)
- Audit log; filing history; analytics (owner/accountant)
- Note: analytics/reads may use default company instead of active company in some paths (multi-company gap)

### Employee portal
- View payslips; acknowledge; download; profile edit (safe fields direct, sensitive → change request); leave request

## Not supported / limited for pilot

| Feature | Status | Detail |
|---|---|---|
| Daily worker payroll | Not supported in worksheet | Use established daily-worker workflow; worksheet rejects daily workers |
| Password reset (self-service) | Disabled | Support-only; no reset flow |
| MFA at login | Not enforced | Only at payroll approval |
| Bulk employee import UI | No matching UI | Quick Start is paste/JSON only; pilot CSV template columns don't match API contract |
| `.xls` Excel files | Advertised but unsupported | openpyxl reads `.xlsx` only |
| CSV money with commas/ETB prefix | Rejected | `"6,000"` or `"ETB 5000"` rejected as invalid numeric (XLSX path accepts via `parse_salary`) |
| Undo approval | Routed but always refuses | Dead feature |
| Settlement with leave encashment | Blocked until leave-pay basis confirmed | Company must confirm basis/divisor |
| Multi-company reports | Partial | Some reports read default company, not active company |

## Calculation engines (two live)

| Engine | Used by | Status |
|---|---|---|
| Legacy `calculate_payroll` | CSV upload | All allowances taxable; no exemption engine |
| Catalog `payroll_elements` | Worksheet, review, approval | Full exemption engine with caps |

Same employee can get different numbers across paths. Engine unification is deferred (PLAN Next item 5).

## Limits

| Limit | Value |
|---|---|
| Quick Start import | 500 employees max |
| Free tier employee cap | 10 employees |
| Overtime | day 4h, week 12h, month 20h, year 100h; divisor 208 |
| Absences | 0–30 whole days |
| Overtime hours | 0–200 in half-hour steps |
| Bonus/advance | 0–9,999,999,999.99, 2 decimal places |
| CSV upload | 5,000 rows max |

## Cross-references

- `docs/pilot/release-blockers.md` — P1-01 (two engines)
- `docs/pilot/financial-verification.md` — calculation rules and golden values
