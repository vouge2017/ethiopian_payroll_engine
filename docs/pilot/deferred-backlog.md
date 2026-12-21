# Deferred Backlog — EthioPayroll Pilot Launch

**Branch:** `feat/pilot-launch-sprint`
**Status date:** Mon Dec 21 2026
**Purpose:** Items intentionally deferred past pilot launch, one line each with reason. Do not start these in the pilot session.

## Deferred items

| ID | Item | Reason |
|---|---|---|
| D-01 | Engine unification: route CSV/Quick Start through `payroll_elements`; prove parity with shared golden test | PLAN Next item 5; size L, risk medium-high; do after rules are fixed once |
| D-02 | Durable payslip storage (Postgres bytea or object storage; regenerate on demand from snapshot) | PLAN Next item 6; size M, risk medium |
| D-03 | Production worker (Redis/RQ) running | No worker in production compose; size M |
| D-04 | Key escrow for `DB_ENCRYPTION_KEY`; offline backup | Losing key loses bank/TIN data; size M |
| D-05 | Automated daily `pg_dump` to off-site storage; restore drill | Neon Free keeps 6 hours history; size M |
| D-06 | Bulk employee import UI matching pilot CSV template | Quick Start is paste/JSON only; product decision needed |
| D-07 | Self-service password reset | Deliberately disabled (support-only) |
| D-08 | MFA enforcement at login | Only at approval currently |
| D-09 | Remove or fix `/payroll/<run_id>/undo-approval` (always refuses) | Dead feature; low priority |
| D-10 | Multi-company report consistency (reports read default company, not active) | Medium; requires careful routing audit |
| D-11 | Per diem statutory review (lower of 4%/500, managers 5%/1000, >25 km) | Unreviewed; adviser confirmation needed |
| D-12 | Home-to-work transport ETB 600 applied as separate type | Defined but not applied |
| D-13 | Hardship statutory cap (currently no caps → fully exempt) | Cap unknown; adviser confirmation needed |
| D-14 | Tax rule lookup failure: log or raise instead of silent default brackets | Silent fallback hides misconfiguration |
| D-15 | Amharic payslip label correction | Wrong `name_am` strings; needs native-speaker review |
| D-16 | `test_pay_item_settings.py` 120s timeout fix | Environmental on this machine; passes standalone |
| D-17 | Daily worker payroll in worksheet | Worksheet rejects daily workers; separate workflow exists |
| D-18 | Settlement leave encashment unblocked (company confirms basis/divisor) | Blocked until company confirmation |
| D-19 | Deployment to Render; production smoke test | Never deploy per AGENTS.md; owner authorization required |
| D-20 | e-Tax / ERCA portal direct filing integration | Manual export must be right first |
| D-21 | Afaan Oromo UI | Amharic not correct yet |
| D-22 | Push notifications, webhooks, mobile PWA | Not needed for one pilot accountant's month |
| D-23 | Billing / plans enforcement | No paying customers yet |
| D-24 | Platform admin control plane and analytics | One pilot does not need them |
| D-25 | Excel diff check onboarding improvements | Engine rules need fixing first |
| D-26 | Upgrade `EncryptedType` to `StringEncryptedType` | Needs careful data migration |
| D-27 | Historical PAYE difference report for locked months | Correction procedure not confirmed (Q4) |

## Cross-references

- `docs/pilot/release-blockers.md` — active P0–P3 blockers
- `PLAN.md` → "4. Parked ideas" — additional parked items
