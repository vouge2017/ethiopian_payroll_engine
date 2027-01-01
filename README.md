# 🇪🇹 Ethiopian Payroll Engine

A web-based payroll system for Ethiopian SMEs. Calculates income tax (2025 brackets), POSSA pension, generates payslips, bank files, and ERCA/PSSA reports.

Current development checkout on this machine: `D:\ethiopian_payroll_engine\payroll-pr8-integration`.
Start with the current summary in [STATUS.md](STATUS.md) and the next bounded
task in [WORK_ORDERS.md](docs/WORK_ORDERS.md). [AGENTS.md](AGENTS.md) records the
working procedure for future sessions. Other payroll folders preserve earlier
or unfinished work; do not delete them to simplify the layout.

The monthly journey is a review branch. Tested, merged, deployed and practitioner
accepted are separate states; consult STATUS.md before choosing a starting point.

## Quick Start (Local Development)

```bash
# 1. Clone
git clone https://github.com/vouge2017/ethiopian_payroll_engine.git
cd ethiopian_payroll_engine

# 2. Install dependencies
pip install -r requirements-lock.txt

# 3. Set environment variables
export DATABASE_URL="sqlite:///app.db"
export SECRET_KEY="dev-change-in-production"
export DB_ENCRYPTION_KEY="dev-key-not-secure"
export FLASK_APP=run.py

# 4. Initialize database
# SQLite (local development): create the tables and stamp the migration head.
# Use `flask db upgrade` instead when DATABASE_URL points at PostgreSQL; several
# migrations use ALTER TABLE forms that SQLite cannot run.
flask init-db

# 5. Seed the 2025 tax rule (required before any payroll calculation)
flask seed-tax-rules

# 6. Seed the national holiday calendar (current year and next)
flask seed-holidays

# 7. Optional: load demo data (company + owner login admin@demo.com / password123)
flask seed-db

# 8. Run
flask run
# → http://localhost:5000
```

Open `http://localhost:5000`, create an account, and start adding employees.

## Year rollover

Nothing in the code is tied to a particular year; these are the only yearly
tasks:

- **Holidays** — run `flask seed-holidays` once a year to add the coming
  year's national holidays. The dates are computed from the calendar rules,
  not a fixed table: Enkutatash is 11 Sep or 12 Sep (in 2027, before the 2028
  leap year), Meskel follows 16 days later, Timket is 19 Jan or 20 Jan in
  Gregorian leap years, Genna is always 7 Jan, and Orthodox Easter comes from
  the Julian computus. Lunar holidays (Mawlid, Eid al-Fitr, Eid al-Adha) are
  not guessed; record each announced date with `add_national_holiday()`.
- **Tax and leave rules** — dated rule versions. Payroll and leave accrual
  use the rule effective on the date being calculated, so a new proclamation
  is added as a new rule with its own effective date and old payrolls keep
  the rule they ran under. The 2025 rule (Proclamation 1395/2025) stays
  active until a newer one is seeded.
- **Leave balances** — annual entitlement is accrued on first use for the
  year requested (seniority and rule taken at 31 December of that year), and
  approved leave is always booked to the leave's own year, so a new calendar
  year needs no manual rollover.

## Features

- **Tax calculation** — Ethiopian 2025 progressive brackets (Proclamation No. 1395/2025)
- **Pension** — 7% employee / 11% employer on basic salary (Proclamation No. 715/2011)
- **Payroll processing** — CSV upload, spreadsheet editor, approval workflow
- **PDF payslips** — Company-branded, with tax bracket breakdown
- **Bank files** — CBE, Dashen, Awash, BOA, Wegagen, NIB, Bunna, Zemen, Lion, Telebirr, M-Pesa
- **ERCA/PSSA reports** — Excel format for tax and pension filings
- **Leave management** — Annual, sick, maternity, paternity, special leave
- **Multi-tenancy** — Structural data isolation between companies
- **Employee portal** — Self-service payslips, leave requests, profile
- **MFA** — TOTP-based two-factor authentication
- **Audit trail** — SHA-256 hash chain for tamper detection

## Tech Stack

- **Backend:** Flask 3.1, SQLAlchemy 2.0, Flask-Login, Flask-Migrate
- **Database:** PostgreSQL (production), SQLite (development)
- **PDF:** ReportLab
- **Auth:** Flask-Login + pyotp (MFA)
- **Monitoring:** Sentry (optional)

## Deployment and release flow

`render.yaml` deploys the `main` branch. Never push directly to `main` and never
deploy from an AI session. Use a branch, a draft pull request and review:

```bash
# Start from the accepted baseline on a named branch
git fetch origin
git switch -c fix/short-description origin/main

# Make and test one bounded change, then push the branch
git push -u origin fix/short-description

# Open a draft PR; a human reviews and merges it
gh pr create --draft --base main --head fix/short-description
```

Only a reviewed merge to `main` may trigger Render. The owner's explicit
go-ahead is required before merging, force-pushing or deploying.

Required environment variables in the Render dashboard:
- `SECRET_KEY` - auto-generated
- `DB_ENCRYPTION_KEY` - auto-generated
- `SENTRY_DSN` - optional, for error monitoring

## Testing

```bash
# Install the runtime pins and test-only PDF reader
pip install -r requirements-lock.txt -r requirements-test.txt

# Run the full suite in isolated subprocesses (native PostgreSQL cases skip
# without TEST_DATABASE_URL). --jobs N runs N test files at a time.
python run_tests.py --continue
python run_tests.py --continue --jobs 4

# Run with coverage
python -m pytest --cov=payroll_engine

# Write-capable browser tests require the controlled local launcher
# (scripts/local_e2e_server.py), an explicit loopback target and an explicitly
# disposable, verified empty SQLite test database (PostgreSQL and other
# database targets are refused). The launcher validates the database before
# importing the app, writes a credential-free lease file bound to the database
# fingerprint and serves a per-launch database identity endpoint. Standalone
# scripts refuse missing leases, arbitrary localhost servers, production
# targets, inherited mismatched databases and cross-origin redirects. Browser
# contexts block service workers and validate redirects before following them.
#
# Terminal 1: start the controlled launcher; it prints E2E_LAUNCHER_LEASE=...
E2E_BASE_URL=http://127.0.0.1:5000 \
E2E_DATABASE_URL=sqlite:///C:/Temp/payroll_e2e_test.db \
python scripts/local_e2e_server.py --port 5000

# Terminal 2: run a standalone write-capable script with the printed lease
E2E_BASE_URL=http://127.0.0.1:5000 \
E2E_DATABASE_URL=sqlite:///C:/Temp/payroll_e2e_test.db \
E2E_LAUNCHER_LEASE=<printed-lease-file> \
python scripts/e2e_test.py
```

The Playwright config starts the controlled launcher itself and refuses an
existing server on the target port:

```bash
cd playwright
npm install
BASE_URL=http://127.0.0.1:5000 \
E2E_DATABASE_URL=sqlite:///C:/Temp/payroll_e2e_playwright_test.db \
npm test
```

`pytest` must be invoked as `python -m pytest` (or through `run_tests.py`), never
as a bare `pytest` command.

## UI/UX Quality Audits

The platform ships with an automated **UI/UX evaluation toolchain** in [`qa/`](qa/) covering the core frontend-engineering skill areas: accessibility, responsive mobile/web screens, network resilience, and performance.

```bash
cd qa
npm install          # one-time setup

npm run audit:a11y         # WCAG 2.1 A/AA accessibility scan (axe-core)
npm run audit:responsive   # mobile 360/375/414px, tablet 768px, desktop 1440px checks + screenshots
npm run audit:pwa          # manifest, service worker & offline behaviour
npm run audit:lighthouse   # throttled-network performance, a11y, best practices, SEO scores
npm run audit:all          # run everything; reports land in qa/reports/
```

See **[UI_UX_SKILLS_EVALUATION_GUIDE.md](UI_UX_SKILLS_EVALUATION_GUIDE.md)** for the full skill matrix, targets, and how to read the reports.

## Project Structure

```
payroll_engine/
├── __init__.py          # App factory
├── main.py              # Dashboard, setup, company switching
├── employees_bp.py      # Employee CRUD, overtime, deductions, leave
├── payroll_bp.py        # Payroll upload, processing, approval
├── reports_bp.py        # ERCA, pension, bank, filing history
├── portal_bp.py         # Employee self-service portal
├── settings_bp.py       # Company settings, team management
├── api.py               # REST API with Bearer token auth
├── models.py            # SQLAlchemy models with tenant isolation
├── payroll.py           # Core calculation engine
├── tax.py               # Tax brackets (Proclamation 1395/2025)
├── pension.py           # Pension rates (Proclamation 715/2011)
├── services/            # Business logic layer
├── templates/           # Jinja2 HTML templates
└── fonts/               # Ethiopian fonts for PDF generation
```

## License

MIT
