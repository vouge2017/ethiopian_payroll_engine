# Release Blockers — EthioPayroll Pilot Launch

**Branch:** `feat/pilot-launch-sprint`
**Status date:** Mon Dec 21 2026
**Classification:** P0 = blocks all launch levels; P1 = blocks Level 2/3; P2 = blocks Level 3 only; P3 = advisory, does not block launch

**Evidence types:** `executed` = proven by test/browser run; `static_inspection` = code review only; `docs_claim` = documentation assertion, not independently verified.

## P0 — Blocks all launch levels

None identified. The core payroll calculation path (PAYE, pension, overtime, transport exemption, worksheet review/approval) is verified by golden tests and the browser customer journey.

## P1 — Blocks Level 2 (guided parallel payroll) and Level 3 (limited production)

| ID | Finding | Launch level | Evidence | Detail |
|---|---|---|---|---|
| P1-01 | Two calculation engines live (CSV/legacy vs worksheet/elements) | L2, L3 | `static_inspection` | `payroll_workflow.py:129` calls legacy `calculate_payroll(basic, allowances)` with all allowances taxable; worksheet uses `payroll_elements`. Same employee can get different numbers. Fix: route CSV/Quick Start through `payroll_elements` or prove parity with a shared golden test (PLAN Next item 5). |
| P1-02 | No durable payslip storage | L2, L3 | `static_inspection` | `UPLOAD_FOLDER` defaults to `/tmp/uploads`; Render redeploy wipes PDFs. Fix: store PDFs durably or regenerate on demand from snapshot (PLAN Next item 6). |
| P1-03 | No worker runs in production | L3 | `static_inspection` | Production Dockerfile lacks Redis/worker; background PDF generation and disbursement jobs cannot run. |
| P1-04 | `AUDIT_PROGRESS.md` missing | L1, L2, L3 | `static_inspection` | C-01/C-02 and 14 regulatory verification items unavailable. Substitutes used (`LEGAL_SOURCE_VERIFICATION_REGISTER.md`, `docs/decisions/2026-10-25-payroll-rules.md`, `PLAN.md`). No legal certification claimed. |

## P2 — Blocks Level 3 (limited production) only

| ID | Finding | Launch level | Evidence | Detail |
|---|---|---|---|---|
| P2-01 | No PostgreSQL migration/money proof for rounding fixes | L3 | `static_inspection` | Rounding fixes applied; verified on SQLite golden tests and PG spreadsheet journey. Full PG money/schema proof not yet run. |
| P2-02 | Key escrow not established | L3 | `static_inspection` | If `DB_ENCRYPTION_KEY` is lost, bank accounts and TINs are unrecoverable. No offline escrow recorded (PLAN.md "Other things a senior engineer would worry about"). |
| P2-03 | No automated backup/restore | L3 | `static_inspection` | Neon Free keeps only 6 hours of restore history; backups are manual dumps on the owner's PC (PLAN.md). |

## P3 — Advisory, does not block launch

| ID | Finding | Launch level | Evidence | Detail |
|---|---|---|---|---|
| P3-01 | Per diem formula unreviewed | L1, L2, L3 | `docs_claim` | Legacy formula `max(daily*30, basic*4%)` capped at 2,200 explicitly marked unreviewed/not statutory. Catalog per_diem is fully TAXABLE. |
| P3-02 | Home-to-work transport not applied | L1, L2, L3 | `static_inspection` | ETB 600 defined only, not applied as a separate type. |
| P3-03 | Hardship fully exempt (no caps) | L1, L2, L3 | `static_inspection` | Catalog marks hardship PARTIAL with no caps → fully exempt. Statutory cap unknown. |
| P3-04 | Tax falls back to default brackets silently | L1, L2, L3 | `static_inspection` | `tax.py` swallows `TaxRule` lookup errors and uses hard-coded brackets. |
| P3-05 | Amharic payslip labels wrong | L1, L2, L3 | `static_inspection` | Wrong `name_am` strings print on bilingual payslips (PLAN.md). |
| P3-06 | `test_pay_item_settings.py` 120s timeout | L1, L2, L3 | `executed` | Pre-existing environmental timeout on this machine; passes standalone (52 passed). |

## Cross-references

- `docs/pilot/financial-verification.md` — money rounding and golden values
- `docs/pilot/test-results.md` — exact test summary lines
- `docs/pilot/deferred-backlog.md` — items deferred past pilot launch
- `docs/pilot/release-decision.md` — go / no-go recommendation
