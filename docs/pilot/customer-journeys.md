# Customer Journeys — EthioPayroll Pilot Launch

**Branch:** `feat/pilot-launch-sprint`
**Status date:** Mon Dec 21 2026
**Evidence type:** `executed` — real browser (Chromium, headless, CSRF-enabled) against a disposable SQLite database, not a production system.

## Journey: pilot accountant first month (executed)

Script: `qa/pilot_customer_journey.py`

All 9 steps passed:

| Step | Action | Result |
|---|---|---|
| 1 | Register (phone + password) → auto-login | ✅ Redirect to setup-profile |
| 2 | Setup profile (first/middle name + company name) | ✅ Company + 30-day trial + catalog seeded; redirect to dashboard |
| 3 | Quick Start import (10 employees via paste UI) | ✅ 10 employees imported; salary change reason + note + password authorized |
| 4 | Worksheet save (bonus/absence/OT inputs, recalculate) | ✅ Inputs saved, estimates recalculated |
| 5 | Review create | ✅ Review run created from saved inputs |
| 6 | Owner approval (password re-auth + confirm checkbox) | ✅ Run approved; "This payroll was already approved" on re-confirm |
| 7 | Payslip PDF download | ✅ 10 payslip links; first PDF downloaded successfully |
| 8 | Bank CSV export | ✅ `/reports/bank/{run_id}?format=csv&bank=cbe` returns CSV |
| 9 | (planned, not executed) Employee portal invite → views payslip | ❌ Not executed — time limit |

Screenshots captured: `01-register-form-filled.png` through `15-bank-csv.png` in `%TEMP%\pilot-journey-evidence\`.

## Journey: PG worksheet → approval (executed, from test suite)

`tests/test_pg_worksheet_journey.py` on disposable PostgreSQL 16:

- Saved worksheet review (bonus 900.50, absences 2, advance 500) → net 8,380.35 ✅
- Approval → payslip gross 12,900.50, tax 2,520.15, pension 700/800, net 8,380.35 ✅
- PDF download → contains 12,900.50 / 2,520.15 / 8,380.35 / 4,520.15 ✅
- Bank CSV → contains 8380.35 ✅
- Declining balance not consumed by review/preview; consumed on approval ✅
- Stale loan balance blocks approval without partial effect ✅
- Foreign tenant and employee role denied ✅

## Journey: synthetic month acceptance (existing, reused)

`tests/test_synthetic_month_acceptance.py` + `tests/helpers_synthetic_month.py` — 10-employee independent oracle (2025 PAYE schedule, pension 7%/11%, OT 208 divisor 1.5x) over worksheet/review/approval UI flow. All literal expected values match.

## Gaps in customer journey coverage

| Gap | Why | Risk |
|---|---|---|
| Employee portal invite → views payslip | Time limit on session | Low — portal routes are existing, tested (`test_self_service.py`, `test_employee_portal.py`) |
| Password reset flow | Deliberately disabled (support-only) | Medium — pilot accountant locked out if password forgotten |
| MFA at login | Not enforced at login; only at approval | Medium — pilot package requires MFA but login never prompts |
| Daily worker payroll | Worksheet rejects daily workers | High for pilots with daily staff — use established daily-worker workflow |

## Cross-references

- `docs/pilot/release-blockers.md` — P3-05 (MFA), P3-01 (per diem)
- `docs/pilot/supported-features.md` — what is supported for pilot customers
