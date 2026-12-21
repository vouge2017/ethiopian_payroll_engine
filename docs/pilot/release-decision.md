# Release Decision — EthioPayroll Pilot Launch

**Branch:** `feat/pilot-launch-sprint`
**Status date:** Mon Dec 21 2026
**Decision:** NOT YET — conditional go for Level 1 (synthetic demo) only

## Readiness by launch level

| Level | Criteria | Status |
|---|---|---|
| **Level 1 — Synthetic demo** | Golden financial tests pass; customer journey proven in browser; no production data | ✅ Ready |
| **Level 2 — Guided parallel payroll** | Engine parity (two engines live); reporting gaps; multi-company consistency | ⚠️ Conditional — accountant review needed before guided parallel |
| **Level 3 — Limited production** | Deployment, durable payslips, key escrow, backup/restore, PG money proof | ❌ Not ready |

## What must happen before Level 2

1. **Engine parity** — route CSV/Quick Start through `payroll_elements` or prove identical results with a shared golden test (D-01). Currently the same employee can get different numbers across paths.
2. **Accountant review of payroll rules** — per diem, home-to-work transport, hardship caps, and pension eligibility are unreviewed or partially reviewed (P3-01, P3-02, P3-03, D-11, D-12, D-13). A licensed adviser must confirm before real money is calculated.
3. **Role guards verified** — cockpit, api/cockpit, payroll_runs, filing, batch-pdf now guarded; verify no other operator pages are exposed.

## What must happen before Level 3

1. **Deployment** — never deploy per AGENTS.md without owner's explicit go-ahead. Production `create_app()` hard-fails without real SECRET_KEY, PostgreSQL DATABASE_URL, DB_ENCRYPTION_KEY.
2. **Durable payslips** — `/tmp/uploads` is ephemeral; Render redeploy wipes PDFs (D-02).
3. **Key escrow** — losing `DB_ENCRYPTION_KEY` loses bank accounts and TINs (D-04).
4. **Backup/restore drill** — Neon Free keeps 6 hours of history (D-05).
5. **PG money/schema proof** — rounding fixes verified on SQLite and PG spreadsheet journey; full PG money matrix not yet run (P2-01).

## What must NOT be claimed

- **No legal certification** of PAYE/pension rules. Golden values are independent hand calculations.
- **No practitioner acceptance** — no real pilot customers have been onboarded.
- **No production access** — no production database, secrets, or banking info was accessed.
- **No deployment** — never deploy per AGENTS.md.

## Human decisions needed

| Decision | Owner | Deadline |
|---|---|---|
| Confirm payroll rules (per diem, transport, hardship, pension eligibility) | Founder/practitioner | Before Level 2 |
| Authorize engine unification work | Founder | Before Level 2 |
| Authorize deployment and production smoke test | Founder | Before Level 3 |
| Approve key escrow and backup plan | Founder | Before Level 3 |

## Cross-references

- `docs/pilot/release-blockers.md` — all P0–P3 findings
- `docs/pilot/financial-verification.md` — money rules and golden values
- `docs/pilot/test-results.md` — exact test summary lines
- `docs/pilot/operational-readiness.md` — infrastructure and security limits
- `PLAN.md` → "1. Status" and "5. Log" — session record
