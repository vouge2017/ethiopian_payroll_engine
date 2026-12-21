# Operational Readiness — EthioPayroll Pilot Launch

**Branch:** `feat/pilot-launch-sprint`
**Status date:** Mon Dec 21 2026
**Classification:** `executed` = proven by test/browser run; `static_inspection` = code review only; no live deployment performed.

## Infrastructure

| Component | Status | Evidence | Notes |
|---|---|---|---|
| Application | `static_inspection` | Flask 3.1.3, SQLAlchemy 2.1.2, gunicorn 4 workers (`Dockerfile`) | Production `create_app()` hard-fails without real SECRET_KEY, PostgreSQL DATABASE_URL, DB_ENCRYPTION_KEY |
| Database | `static_inspection` | PostgreSQL required in production; SQLite for local dev | No production DB access in this session |
| Cache/queue | `static_inspection` | Redis + RQ worker (`Dockerfile.worker`, `docker-compose.yml`) | No worker runs in production per current compose |
| Background jobs | `static_inspection` | RQ worker for PDFs, disbursement, webhooks | Batch PDF >50 payslips requires Redis |
| Encryption | `static_inspection` | `DB_ENCRYPTION_KEY` required (32-byte hex/base64) | Losing the key loses bank accounts and TINs; no escrow recorded |

## Security (static inspection)

| Area | Status | Finding |
|---|---|---|
| CSRF | `executed` | Enabled on all blueprints; customer journey uses CSRF token header for JSON import |
| Role guards | `fixed` | Added `@role_required('owner','accountant')` to cockpit, api/cockpit, payroll_runs, filing, batch-pdf (were login-only) |
| Tenant scoping | `static_inspection` | `TenantQuery` raises on unfiltered queries for registered models; `Company`, `User`, `UserCompany`, `PayrollValidationResult` not registered |
| Password policy | `executed` | 8–128 chars, upper/lower/digit/symbol, not common/dictionary/keyboard |
| MFA | `static_inspection` | Exists but not enforced at login; only checked at `/payroll/approve` |
| Password recovery | `static_inspection` | Deliberately disabled (support-only); reset requires session key nothing sets |
| Session timeout | `static_inspection` | Idle + absolute timeout enforced; demo mode lacks `_login_time`/`_last_active`/`session.permanent` |
| Audit log | `static_inspection` | Write operations create audit rows; approval records idempotency key |

## Multi-company (static inspection)

| Issue | Status | Finding |
|---|---|---|
| Reports/analytics mix `current_user.company` with `_company_id()` | `static_inspection` | Empty payslips when active company differs from default company |
| Self-service not company-scoped | `static_inspection` | `selfservice_bp` routes find employee by `user_id` only, not company |
| `/payroll/runs` and cockpit lack role guards | `fixed` | Now `@role_required('owner','accountant')` |
| Switch company is GET | `static_inspection` | State-changing GET request |

## Money/schema (executed on SQLite; PG partial)

| Guarantee | Status | Evidence |
|---|---|---|
| Decimal money, ROUND_HALF_UP, round once per step | `executed` | All `quantize` calls fixed; golden tests pass |
| Money columns Numeric(12,2) | `static_inspection` | Schema definition; no migration change this session |
| PG Alembic migration head | `executed` | `pilot_pg_test` migrated; spreadsheet tests pass on PG |

## What cannot be verified without deployment (limits)

- Production Render URL (`PILOT_PACKAGE.md` references it) — not accessed
- Live Redis/RQ worker — not running
- Real bank file submission (CBE dashen, etc.) — CSV format only, not submitted
- Real e-Tax / ERCA filing — export format only, not submitted
- Backup/restore drill — not performed
- Key escrow — not established

## Cross-references

- `docs/pilot/release-blockers.md` — P1-02 (durable payslips), P1-03 (worker), P2-02 (key escrow), P2-03 (backup)
- `docs/pilot/deferred-backlog.md` — deployment, backup, key escrow deferred
