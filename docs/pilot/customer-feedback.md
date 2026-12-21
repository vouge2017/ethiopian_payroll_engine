# Customer Feedback — EthioPayroll Pilot Launch

**Branch:** `feat/pilot-launch-sprint`
**Status date:** Mon Dec 21 2026
**Evidence type:** `static_inspection` — no real pilot customers have been onboarded. Findings are from code review and synthetic journey execution, not practitioner feedback.

## Known customer-facing pain points (from code review)

| # | Issue | Impact | Evidence |
|---|---|---|---|
| 1 | No UI bulk employee import matching pilot CSV template | High — pilot accountant following `Pilot_Package/README.md` rule 1 cannot find a matching screen | `static_inspection` — Quick Start is paste/JSON only; pilot CSV columns differ from API/payroll upload contracts |
| 2 | Password reset unavailable | High — accountant locked out if password forgotten | `static_inspection` — forgot-password deliberately disabled; reset requires session key nothing sets |
| 3 | MFA required by pilot package but not enforced at login | Medium — compliance gap | `static_inspection` — MFA only checked at `/payroll/approve` |
| 4 | Undo-approval routed but always fails | Low — confusing UI | `static_inspection` — `/payroll/<run_id>/undo-approval` always refuses |
| 5 | Cockpit/dashboard/filing/runs accessible by employees | Medium — over-exposure | `fixed` — role guards added this session |
| 6 | Multi-company reports show empty/wrong data | Medium — confusion when switching companies | `static_inspection` — reports/analytics mix `current_user.company` with `_company_id()` |
| 7 | CSV salaries with commas/ETB prefix rejected | Low — data entry friction | `static_inspection` — `float()` on CSV; XLSX path accepts via `parse_salary` |
| 8 | Two calculation engines give different numbers | High — trust risk | `static_inspection` — legacy vs elements engine divergence |
| 9 | Amharic payslip labels wrong | Medium — trust risk on bilingual payslips | `static_inspection` — wrong `name_am` strings (e.g. employer pension "ፀጉሮች 11%") |
| 10 | Payslip PDFs vanish on redeploy | Medium — records lost | `static_inspection` — `/tmp/uploads` ephemeral |

## Synthetic journey findings (executed)

The 9-step customer journey (register → setup → import → worksheet → review → approve → PDF → bank CSV) completed successfully in a real browser. No customer-facing defects were encountered in the happy path.

## What customers have NOT said

No real pilot customers exist yet. No practitioner acceptance has been obtained. All feedback above is inferred from code inspection, not from customer interviews or support tickets.

## Cross-references

- `docs/pilot/release-blockers.md` — P1/P2/P3 findings
- `docs/pilot/deferred-backlog.md` — items deferred (bulk import UI, durable payslips, MFA at login, password reset)
