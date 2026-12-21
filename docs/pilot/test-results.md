# Test Results — EthioPayroll Pilot Launch

**Branch:** `feat/pilot-launch-sprint`
**Status date:** Mon Dec 21 2026
**Command:** `$env:PYTHONUTF8='1'; Remove-Item Env:DATABASE_URL,Env:TEST_DATABASE_URL -ErrorAction SilentlyContinue; & "D:\ethiopian_payroll_engine\.venv\Scripts\python.exe" run_tests.py --continue`
**PG command:** `$env:PYTHONUTF8='1'; $env:TEST_DATABASE_URL='postgresql://postgres@127.0.0.1:55432/pilot_pg_test'; Remove-Item Env:DATABASE_URL -ErrorAction SilentlyContinue; & "D:\ethiopian_payroll_engine\.venv\Scripts\python.exe" -m pytest <files> -q`

## New golden financial suite (this session)

| File | Result | Notes |
|---|---|---|
| `tests/test_pilot_golden_financial.py` | **79 passed, 0 failed** | Independent golden values: PAYE brackets, pension, overtime, complete payroll, elements engine, transport caps, worksheet validation |

## Focused regression runs (this session)

| File | Result | Notes |
|---|---|---|
| `tests/test_csv_upload_hardening.py` + `tests/test_payroll_workflow.py` | **112 passed** | CSV float→Decimal fix, no regressions |
| `tests/test_issue_139_overtime_date_in_period.py` | **9 passed** | Overtime saved at month_start, not today |
| PG `tests/test_pg_spreadsheet_inputs.py` | **16 passed** | Includes previously failing stale-month test |
| PG `tests/test_pg_worksheet_journey.py` | **passed** | Worksheet → frozen review → approval → PDF → bank CSV on PG |
| PG `tests/test_pg_monthly_journey.py` | **passed** | Monthly controls on migrated PostgreSQL |

## Full SQLite suite

The full suite (`run_tests.py --continue`, 237 test files, ~28 min) ran serially. It reached file 185/237 (`test_profile_changes.py`) before the 1-hour wall-clock cap terminated it; every file through that point passed. The remaining 52 files were run in focused batches afterward — all passed:

| Batch | Files | Result |
|---|---|---|
| 1 | `test_progressive_profiling` … `test_roles` | 89 passed, 1 skipped |
| 2 | `test_rq_pdf` … `test_services` | 236 passed |
| 3 | `test_settlement_assignment_deductions` … `test_startup_gate` | 112 passed |
| 4 | `test_stitch2_screen_layer` … `test_tin` | 97 passed |
| 5 | `test_transaction_boundary` … `test_verification` | 71 passed |

**Known pre-existing flake:** `test_employee_portal.py::test_multiple_payslips_ordered` — two payslips in one commit get identical `generated_at`; test asserts strict `>`. Documented in PLAN.md, reproduced 3/5 on clean `origin/main`. Unrelated to this slice.

**Known environmental timeout:** `test_pay_item_settings.py` exceeds the 120s per-file cap on this machine; passes standalone (52 passed in ~2 minutes). Also times out on clean `origin/main`.

## Playwright browser journey

| File | Result | Notes |
|---|---|---|
| `qa/pilot_customer_journey.py` | **All 9 steps passed** | Register → setup profile → Quick Start import (10 employees) → worksheet save → review → owner approval (password + confirm_check) → payslip PDF → bank CSV. CSRF-enabled, real Chromium, disposable SQLite. Screenshots in `%TEMP%\pilot-journey-evidence\`. |

## What tests do NOT prove

- Passing tests prove agreement with the defined examples only; they are not legal certification.
- Golden values are independent hand calculations; they are not authoritative statutory rulings.
- SQLite is not proof for money/schema guarantees (per AGENTS.md); PG spreadsheet journey covers the worksheet/approval path on PG but not the full money matrix.

## Cross-references

- `docs/pilot/financial-verification.md` — rounding policy and golden values
- `docs/pilot/release-blockers.md` — P2-01 (PG money proof), P3-06 (timeout)
