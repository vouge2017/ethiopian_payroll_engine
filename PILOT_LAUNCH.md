# PILOT_LAUNCH.md — EthioPayroll Accelerated Pilot Launch

**Branch:** `feat/pilot-launch-sprint`
**HEAD:** `79311362f80e8a0ac3f5a7e4ebafa9373abceefe` (audited `origin/main` baseline)
**Worktree:** `C:\Users\25191\AppData\Local\Temp\opencode\ethiopayroll-pilot` (disposable)
**Status date:** Mon Dec 21 2026

## Mission

Move EthioPayroll to controlled pilot readiness for 3–5 small Ethiopian businesses (5–50 employees) across Levels 1–3 (synthetic demo, guided parallel payroll, limited production).

Synthetic data only. Never access production employee records, production databases, secrets, or banking info. Never deploy.

## Where the pilot evidence lives

| Document | Purpose |
|---|---|
| `docs/pilot/release-blockers.md` | P0–P3 launch-blocking findings with evidence type and launch-level impact |
| `docs/pilot/financial-verification.md` | Money/schema guarantees, rounding policy, golden values |
| `docs/pilot/test-results.md` | Exact test suite results and summary lines |
| `docs/pilot/customer-journeys.md` | End-to-end synthetic customer journey evidence |
| `docs/pilot/operational-readiness.md` | Static inspection vs executed evidence, operational limits |
| `docs/pilot/supported-features.md` | What is and is not supported for pilot customers |
| `docs/pilot/customer-feedback.md` | Customer-facing findings and limitations |
| `docs/pilot/deferred-backlog.md` | Items intentionally deferred past pilot launch |
| `docs/pilot/release-decision.md` | Go / no-go recommendation with rationale |

## This session: work completed

### 1. Money/schema correctness fixes (Decimal rounding)

Every money `quantize` now uses `ROUND_HALF_UP` explicitly. Previously several code paths relied on the default rounding mode (`ROUND_HALF_EVEN`), which can drift by a cent on half-cent boundaries.

Files changed:
- `payroll_engine/services/payroll_service.py` — leave reductions, percentage deduction, final net quantized with `ROUND_HALF_UP`
- `payroll_engine/services/worksheet_review.py` — sick/unpaid leave, absence reduction, bonus quantized with `ROUND_HALF_UP`
- `payroll_engine/services/settlement_service.py` — settlement amounts, prorated salary, negative-net confirmation quantized with `ROUND_HALF_UP`
- `payroll_engine/payroll.py` — effective tax rate quantized with `ROUND_HALF_UP`
- `payroll_engine/models.py` — `EmployeeDeduction.calculate_deduction` percentage quantized with `ROUND_HALF_UP`

Tests: `tests/test_pilot_golden_financial.py` (79 tests, all pass) covers PAYE bracket boundaries, pension, overtime, complete payroll, elements engine, transport caps, and worksheet validation.

### 2. CSV upload: float → Decimal

`payroll_engine/services/payroll_workflow.py` `parse_and_calculate_payroll` converted CSV salary/allowances via `float(...)`, risking binary float precision before Decimal conversion. Now uses `Decimal(str(...))` directly for CSV and `parse_salary()` (which strips commas, ETB prefix, spaces) for Excel, matching the XLSX path. Invalid rows are collected as row errors, never silently skipped.

### 3. Worksheet stale-month validation

`payroll_engine/services/worksheet.py` `parse_changes` now rejects:
- `period_start` in a future month ("Cannot save worksheet inputs for a future month")
- `period_start` more than 12 months old ("The payroll month is too old")

This fixes the baseline discrepancy where `test_stale_month_and_daily_worker_adjustments_are_rejected` expected `400` but got `302` because no stale-month validation existed.

### 4. Role guards on operator pages

Added `@role_required('owner', 'accountant')` to:
- `/payroll/cockpit`, `/payroll/api/cockpit`, `/payroll/api/cockpit/dismiss`
- `/payroll/runs`
- `/payroll/runs/<run_id>/filing`
- `/payroll/batch-pdf/<batch_id>/status`, `/download`, `/status.json`

Previously these were `@login_required` only, so an `employee` could open them.

### 5. Golden financial test suite (new file)

`tests/test_pilot_golden_financial.py` — 79 independent golden tests with literal expected values derived by hand from the recorded policy (2025 monthly PAYE schedule, 7%/11% pension on basic, overtime multipliers on basic/208, transport exemption = lower of ETB 2,200 or 25% of basic, worksheet absence as post-tax reduction, rounding once per step with `ROUND_HALF_UP`). No expected value is produced by application code. Validates both the legacy `calculate_payroll` engine and the catalog `payroll_elements` engine against the documented rules.

### 6. Synthetic customer journey (Playwright)

`qa/pilot_customer_journey.py` — real-browser (Chromium, headless, CSRF-enabled) end-to-end journey through a disposable SQLite database:
1. Register (phone + password) → auto-login ✅
2. Setup profile (name + company) → company + trial + catalog ✅
3. Quick Start import (10 employees via paste UI) ✅
4. Worksheet save (bonus/absence/OT inputs, recalculate) ✅
5. Review create ✅
6. Owner approval (password re-auth + confirm checkbox) ✅
7. Payslip PDF download ✅
8. Bank CSV export ✅

All 9 steps passed. Screenshots captured in `%TEMP%\pilot-journey-evidence\`.

## Test results

### Focused runs (this session)

| File | Result |
|---|---|
| `tests/test_pilot_golden_financial.py` | 79 passed |
| `tests/test_csv_upload_hardening.py` | passed (in combined run) |
| `tests/test_payroll_workflow.py` | passed (in combined run) |
| `tests/test_issue_139_overtime_date_in_period.py` | 9 passed |
| PG `tests/test_pg_spreadsheet_inputs.py` | 16 passed (incl. previously failing stale-month test) |
| PG `tests/test_pg_worksheet_journey.py` | passed |
| PG `tests/test_pg_monthly_journey.py` | passed |
| Playwright `qa/pilot_customer_journey.py` | All 9 steps passed |

### Full SQLite suite

The full suite (`run_tests.py --continue`, 237 test files) was run serially. It reached file 185/237 (`test_profile_changes.py`) before the 1-hour wall-clock cap terminated it; every file through that point passed. The remaining 52 files were run in focused batches afterward — all passed (89 + 236 + 112 + 97 + 71 = 605 tests across the remaining files).

The known pre-existing flake `test_employee_portal.py::test_multiple_payslips_ordered` (two payslips in one commit get identical `generated_at`) is documented in PLAN.md and is unrelated to this slice.

## Known limitations (honest, not claimed as passing)

- **`AUDIT_PROGRESS.md` missing.** C-01/C-02 and 14 regulatory verification items could not be retrieved. Substitutes used: `LEGAL_SOURCE_VERIFICATION_REGISTER.md`, `docs/decisions/2026-10-25-payroll-rules.md`, `PLAN.md`. No legal certification claimed.
- **Production/render/worker readiness** cannot be live-verified without deployment/external access. Documented as static inspection vs executed evidence.
- **Per diem formula** (`max(daily*30, basic*4%)` capped at 2,200) explicitly marked unreviewed/not statutory.
- **Home-to-work transport** ETB 600 defined but not applied as a separate type.
- **Hardship** is PARTIAL exempt with no caps (fully exempt in elements engine).
- **Pension uses basic only**, 7%/11%, no statutory ceiling; `PENSION_DEDUCTED_BEFORE_TAX=False` (PAYE on gross taxable before 7% employee pension; RC-38000-01 closed).
- **Two calculation engines** remain live (CSV/legacy vs worksheet/elements) — same employee can get different numbers.
- **Tax falls back to default brackets silently** if `TaxRule` lookup fails.
- **Amharic labels on payslip items** are wrong in places (documented in PLAN.md).
- **Payslip PDFs on ephemeral disk** (`/tmp/uploads`) — wiped on Render redeploy.
- **No worker runs in production** (no Redis/worker in the production Dockerfile setup).

## Launch readiness summary

| Level | Status |
|---|---|
| Level 1 — Synthetic demo | ✅ Ready — golden tests pass, customer journey proven in browser |
| Level 2 — Guided parallel payroll | ⚠️ Conditional — engine parity and reporting gaps need accountant review |
| Level 3 — Limited production | ❌ Not ready — no deployment, no production DB proof, no key escrow, no durable payslips |

## Next actions

1. Write/confirm `docs/pilot/*` findings documents (this session).
2. Update PLAN.md "1. Status" and "5. Log" with exact test numbers, branch, SHA.
3. Commit verified slice on `feat/pilot-launch-sprint`; push branch only (never `main`).
4. Owner/practitioner review of release decision before any merge or deploy.
