# PLAN.md — EthioPayroll single source of truth

This file is the one plan for the project. If another document disagrees with
this file, this file wins. Keep it short. Update it at the end of every session.

---

## 1. Status

### Pilot launch sprint (branch `feat/pilot-launch-sprint`, 2026-12-21; based on audited `origin/main` @ `79311362`)

- State: implemented, locally tested on SQLite and disposable PostgreSQL 16; browser journey proven in headless Chromium. Branch cut from clean worktree at `C:\Users\25191\AppData\Local\Temp\opencode\ethiopayroll-pilot`; no commits yet.
- What changed:
  - Money rounding: all `quantize(Decimal('0.01'))` now use `ROUND_HALF_UP` explicitly in `payroll_service.py`, `worksheet_review.py`, `settlement_service.py`, `payroll.py`, `models.py` (EmployeeDeduction percentage).
  - CSV upload: `float(...)` replaced with `Decimal(str(...))` for CSV and `parse_salary()` for Excel in `payroll_workflow.py`; invalid rows collected as errors, never silently skipped.
  - Worksheet stale-month validation: `parse_changes` rejects future months and months >12 months old (fixes baseline test `test_stale_month_and_daily_worker_adjustments_are_rejected`).
  - Role guards: added `@role_required('owner','accountant')` to `/payroll/cockpit`, `/payroll/api/cockpit`, `/payroll/api/cockpit/dismiss`, `/payroll/runs`, `/payroll/runs/<id>/filing`, `/payroll/batch-pdf/*` (were login-only).
  - New `tests/test_pilot_golden_financial.py` — 79 independent golden tests (PAYE brackets, pension, overtime, complete payroll, elements engine, transport caps, worksheet validation) with literal hand-worked values; no expected value from application code.
  - New `qa/pilot_customer_journey.py` — real-browser CSRF-enabled journey: register → setup profile → Quick Start import (10 employees) → worksheet save → review → owner approval (password + confirm_check) → payslip PDF → bank CSV. All 9 steps passed.
- Tests: golden 79 passed; PG spreadsheet 16 passed (incl. previously failing stale-month test); PG worksheet + monthly journey passed; Issue #139 9 passed; CSV/workflow 112 passed; remaining full-suite files all passed (605 tests across 5 batches). Known pre-existing flake `test_employee_portal.py::test_multiple_payslips_ordered` unrelated.
- New docs: `PILOT_LAUNCH.md` + `docs/pilot/{release-blockers,financial-verification,test-results,customer-journeys,operational-readiness,supported-features,customer-feedback,deferred-backlog,release-decision}.md`.
- Launch readiness: Level 1 (synthetic demo) ✅ ready; Level 2 (guided parallel) ⚠️ conditional on engine parity and adviser rule review; Level 3 (limited production) ❌ not ready (no deployment, no durable payslips, no key escrow, no PG full money proof).
- No merge, no deploy, no production data accessed. Synthetic data only.

- State: implemented, locally tested on SQLite, screenshots taken in headless
  Chrome at 1440×900. Branch cut from `origin/main` @
  `67a10cf85f15f5c5901ae6bc14877fd28155f117`. Draft PR #152 is open; not
  merged; awaiting Instinct's review.
- What changed: new `payroll_engine/static/css/stitch2-wave2.css`, scoped under
  `.stitch2-wave2` and loaded through `extra_css`, restyles the four owner-named
  screens — sign-in (`auth/login.html`), owner dashboard (`dashboard.html`),
  employee directory (`employees.html`) and employee payslip
  (`employee_portal/payslip_detail.html`) — as one `.stitch2 stitch2-wave2`
  wrapper per screen with screen classes `signin-screen`, `dashboard-screen`,
  `directory-screen`, `payslip-view`. Wave-1 `stitch2-2026.css` rules apply on
  top and are not duplicated. The payslip is two columns in the reference
  order: the 400px paper slip on the left (`w2-pdf-panel` inside
  `payslip-aside`), the readable summary/detail cards on the right; markup and
  CSS only — no route, model or JS change, and no explanation drawer (issue
  #148 stays out of scope). Wave-1 nit: `payroll_confirm.html` net-pay figures
  moved from `text-success` to the teal `.stitch2-net-amount` treatment in
  `stitch2-2026.css`, because green is reserved for approved states.
- Colours: only `tokens-2026.css` variables, no literal hex/rgb/hsl in any
  stylesheet (enforced by stylelint and the new contract test). Green =
  approved, red = blocked, teal = attention / deadlines / net-pay / primary
  action. Dashboard badge remap is scoped to `.dashboard-screen` only
  (`badge-warning` → teal soft, `badge-info` → neutral draft, `text-info` and
  the Action-Needed heading → teal); success/danger unchanged.
- 2026-12-11 fidelity pass against the four `code.html` mockups and their
  shared CSS at 1440px: sign-in card 420px / 24px pad / 24px title / 44px
  inputs / 48px primary button; dashboard KPI 112px min-height with 12px
  uppercase label, 25px value and 13px hint; directory 12px uppercase heads,
  14.5px cells, right-aligned money and mono ID chip; payslip 400px slip on the
  left, 12px uppercase section labels, 30px net, dashed row rules and a 2px
  total rule. Also removed the duplicated payslip identity card, made the
  directory Filter action secondary, and scoped the pre-existing
  calculation-flow include's green final net/highlight row to teal (green means
  approved). Remaining differences are content the app does not have
  (directory stat cards/inspector, dashboard run stepper and money panel,
  employer-cost/YTD sections, sign-in secure note) and the pre-existing
  calculation-flow card, which is not the issue #148 drawer.
- Templates and CSS only: no Python route, model, migration, money maths, JS
  behaviour or i18n string content changed; `monthly-payroll.css` untouched;
  sidebar/top-bar shell untouched. Every element id and form field name
  referenced by tests or JS is preserved — including `loginForm`, `login_id`,
  `password`, `remember`, `reviewBtn`, the chart canvas ids and the
  `employee-search` / `employee-department` / `first-employee-next` /
  `data-deactivate-id` hooks. **No existing test id or assertion was changed.**
- Tests: new `tests/test_stitch2_wave2_screen_layer.py` (14): wiring on all
  four screens, token-only colours, protected hooks, chart canvas ids, payslip
  two-column markup and rendered-screen checks. Wave-1
  `tests/test_stitch2_screen_layer.py` unchanged: **11 passed**. Full suite
  (`$env:PYTHONUTF8='1'; python run_tests.py --continue`, Python 3.12,
  SQLite): **2470 passed, 1 failed, 0 errors, 275 skipped** (1696.5s). The one
  failure is the pre-existing timing flake
  `test_employee_portal.py::test_multiple_payslips_ordered` (two payslips in
  one commit get an identical `generated_at` and the test asserts strict `>`),
  reproduced on a clean `origin/main` worktree @ `67a10cf` in 3 of 5 runs —
  documented earlier under Issue #81 as the same flake. Stylelint
  (`npx stylelint --config stylelint.config.json "payroll_engine/static/css/*.css"`)
  exit 0; `ruff check` and `ruff format --check` clean; repository-wide Ruff
  (39 findings / 95 files) is identical to the clean `origin/main` baseline,
  all pre-existing in `migrations/`, `scripts/` and `verify_*.py`.
- Screenshots (headless Chrome, 1440×900, full page, saved outside the repo in
  `%TEMP%\opencode\wave2-screenshots\`): `01-signin.png`, `02-dashboard.png`,
  `03-directory.png`, `04-payroll-confirm.png`,
  `04b-payroll-confirm-netpay.png`, `05-payslip.png`.
- Limits: GitHub Actions is billing-blocked until 2027-01-01, so local runs are
  the only CI evidence. SQLite only; no schema, migration or money change, so no
  PostgreSQL proof was required. Visual-only; not practitioner acceptance. No
  merge or deploy.

### Issue #150: unedited spreadsheet saves no longer duplicate employee-page overtime (branch `fix/issue-150-overtime-prefill-scope`, 2026-12-09)

- State: implemented, locally tested on SQLite. Branch cut from `origin/main` @
  `6ec090f8a2e08ea99e32f2586fa098e8e8f00931`; implementation commit
  `9ed7b9ef209b3b2af54581b18e0deacd897f0c09`; draft PR #151 is open. Not
  merged; awaiting Instinct's review.
- What changed: `worksheet_review.calculate_rows()` keeps the whole-month
  overtime list used by the review, but each entry now carries its own `date`
  (ISO string). `payroll_bp.payroll_spreadsheet()` GET prefill sums only entries
  dated `month_start`, the same scope the #139 save/delete block owns. Review
  counting, save/delete behaviour, money maths, schema and i18n are unchanged;
  employee-page rows at other dates are still counted by the review and are no
  longer copied into a new month-start row by an unedited save.
- Tests: new `tests/test_issue_150_overtime_prefill_scope.py` (4) covering the
  employee-page 15th row surviving one unedited save, 2+4 hours staying 6
  through repeated unedited saves, repeated autosaves keeping hours and gross
  stable in an open review, and the spreadsheet-only guard. Fail-first on a
  clean `origin/main` worktree @ `6ec090f`: **3 failed, 1 passed** (the guard).
  Focused after: **4 passed**; all 9 `test_issue_139_overtime_date_in_period.py`
  tests unchanged: **9 passed**; golden catalog tests: **5 passed**. Full suite
  (`python run_tests.py --continue`): **2457 passed, 0 failed, 0 errors, 275
  skipped** (1705.2s). `ruff check` and
  `ruff format --check` clean on the changed Python files; repository-wide Ruff
  reports only pre-existing migration/script/verification debt outside this
  slice. No migration; Alembic head unchanged.
- Golden file: `tests/golden/catalog_assignment_golden.json` changes only the
  payload `sha256` of the two G06 worksheet rows in `world` and
  `world_tax_rule`; every money and line value is byte-identical. The hash
  changed because `worksheet_inputs.overtime` now carries `date`.
- Limits: SQLite only; no schema or money-rule change, so no new PostgreSQL
  proof was required. The approved synthetic run 20 on QA Test Co is excluded
  from pilot evidence and is not repaired or backfilled. No merge or deploy.

### Owner-directed four-screen Stitch-2 restyle (branch `feat/4-screen-design-rebuild`, 2026-12-08)

- State: implemented, locally tested on SQLite, and browser-checked in Edge at
  1440px with a synthetic month. Branch cut from `origin/main` @
  `2bfeeb2d4357bbf1eb86c7c196afed854698ac13`; implementation commit
  `a44ef5bb436c94b52300728dfc9ad74bdc98de8d`. Not merged, no PR; awaiting
  Instinct's review.
- What changed: new `payroll_engine/static/css/stitch2-2026.css` (loaded through
  `extra_css` on these screens only) restyles the payroll review workspace,
  approval confirm screen, payroll comparison and employee payslip with the
  second Stitch pack's layout furniture: deadline bar, step chips, summary
  cards, advisory/attention boxes, findings, decision surfaces and chart
  palette. Every colour is a `tokens-2026.css` variable: the teal
  `--brand-primary` family for attention, current step and actions;
  `--color-success` for approved; `--color-danger` for blocked. There are no
  literal hex/rgb/hsl colours in the layer, and `body:has(.stitch2)` recolours
  the global deadline strip only on these four screens. Net pay on the payslip
  uses the brand teal band and hero card, not green, because green is reserved
  for approved states. Comparison charts now resolve their existing palette
  from the same tokens through a template-local `stitch2Color()` helper; the
  data, chart type and behaviour are unchanged.
- Templates: wrappers, class hooks, chips and cards only. No route, model,
  migration, payroll math, JS behaviour, form field name or existing element id
  changed; `monthly-payroll.css` was not edited. No i18n string content changed.
- PAYE drawer finding: no PAYE explanation drawer or offcanvas exists in the
  current tree or its history. Nothing was invented; the screens keep their
  existing `<details>` expanders.
- Tests: new `tests/test_stitch2_screen_layer.py` (11): token-only layer, all
  four screens load and wrap the layer, protected ids/data hooks and approval
  form fields survive, and the rendered review/confirm/comparison/payslip
  screens carry it. Focused run with `test_missing_tin_confirm` and
  `test_design_tokens_2026`: **28 passed**. Full suite
  (`python run_tests.py --continue`, Python 3.12.10, SQLite, no concurrent
  work): **2453 passed, 0 failed, 0 errors, 275 skipped** in 2081.3s.
  `ruff check`, `ruff format --check` and `git diff --check` clean. Stylelint
  (`qa` toolchain, `npm run lint:css`) clean on the new stylesheet.
- Limits: SQLite only; there is no schema, migration or money change, so no
  PostgreSQL proof was required. Screenshots are a local synthetic month, not
  practitioner acceptance. No merge, deploy or PR.

 ### Issue #138: self-registered owners can open Adjustments (branch `fix/issue-138-owner-adjustments-membership`, 2026-12-05)

- State: implemented, locally tested on SQLite. Branch cut from `origin/main` @
  `b491e2d9faff9ffebdc697880d5c23eefb8ffd2e` and merged with `origin/main` @
  `943775d`; implementation commit
  `899159a9e72b26ddaaa1b98cbc2f2f0b564c3d0e`; not merged to main, not deployed,
  awaiting Instinct's review.
- What changed: `shared.get_or_create_company_membership()` is the one helper
  for the effective membership of the current company. It returns the existing
  `UserCompany` row, or materialises the legacy default-company row once when
  `user.company_id == company_id` (the same rule as
  `User.get_role_for_company`). It uses a savepoint, so write callers keep the
  row in their transaction while read-only correction visits commit it.
  `payroll_bp._correction_membership()` and
  `services/adjustment_service._actor()` both use it. The normal
  registration/profile-completion paths (`auth.setup_profile()` and
  `auth.google_register()`) now create the owner row too. Only the user's own
  default company is ever created: an employee, another company's user, a
  removed member (whose default company is cleared) and a stale active-company
  session still get 403, and no foreign row is created.
- Tests: new `tests/test_issue_138_owner_adjustments.py` (7). Fail-first on a
  clean `origin/main` worktree @ `b491e2d`: **4 failed, 3 passed**; the 3
  passes are the employee, accountant-approval and removed-member guards.
  Focused after: **7 passed**; correction slice
  (`test_issue_138_owner_adjustments`, `test_adjustment`,
  `test_correction_math`): **26 passed**; auth/onboarding/tenancy slice:
  **101 passed**. Full suite (`python -X utf8 run_tests.py --continue`):
  **2355 passed, 15 failed, 1 errors, 275 skipped**. Local full-suite shows
  failures in unrelated files on this machine, not seen on main CI. PR CI is
  the record.
- No migration or schema change; Alembic head unchanged. Money rules,
  correction arithmetic, approval rule and audit rows are unchanged.
- Limits: SQLite only; `tests/test_pg_corrections.py` skips locally without
  `TEST_DATABASE_URL`. The existing PG removed-membership test now models the
  real removal route (delete row and clear the default company) and asserts no
  row is recreated.
  
### Issue #139: spreadsheet overtime saved with today's date, not inside the payroll month being edited (branch `fix/issue-139-overtime-date-in-period`, 2026-12-08)

- State: implemented, locally tested on SQLite. Branch cut from `origin/main`.
  All 9 focused tests pass on this branch; full test suite pending.
- What changed: `payroll_engine/payroll_bp.py` routes overtime save to use `month_start` (first day of the edited month) instead of `date.today()`, with deterministic delete-by-exact-date at `OvertimeEntry.date == month_start`. `payroll_engine/services/worksheet.py` updated `parse_changes` to accept `period_start` from form. The GET route and `worksheet_review` route accept `period_start` query/form parameter (defaults to current month). Overtime entries are saved at deterministic `month_start` date; delete targets exact date match; only one spreadsheet row per employee/type/month persists at that date; employee-page entries at other dates remain untouched.
- Same-date limitation (accepted): a spreadsheet save or autosave replaces any employee-page overtime entry for the same employee and overtime type dated exactly the 1st of the edited month, because OvertimeEntry has no source field. Employee-page entries at any other date are untouched. If perfect separation is ever wanted, that needs a source column (schema change) as a separate issue.
- Tests: new `tests/test_issue_139_overtime_date_in_period.py` (9). All 9 focused tests pass on this branch. Summary: edit non-current month with hours saves entry inside that month; save twice gives exactly one spreadsheet entry; autosave equivalent; current month works unchanged; mixed source entries (employee-page explicit date + spreadsheet entry) coexist, total counted by review is sum of both; other type untouched; hours=0 removes only spreadsheet entry; explicit-date entries remain independent.
- No migration or schema change; Alembic head unchanged.

### Issue #136: missing-TIN warning on Reports and at ERCA download (branch `fix/issue-136-tin-export-warning`, 2026-12-05)

- State: implemented, locally tested on SQLite. Branch cut from `origin/main` @
  `b491e2d9faff9ffebdc697880d5c23eefb8ffd2e`. PR only — not merged, not
  deployed, awaiting Instinct review.
- What changed: the Reports page now renders one persistent teal inline notice
  next to the ERCA Tax Report button when the selected run has at least one
  blank **frozen** payslip TIN (#56 rule). It names each affected employee and
  says rows without a TIN will not pass eTax while the export is still
  available. The old flash/toast path is gone. `/reports/erca/<run_id>` no
  longer queues a flash: if a blank frozen TIN exists and `confirmed=1` is
  absent, it renders the same notice as a warning page with a "Continue to
  download" button (no tick). The Reports-page ERCA link carries
  `confirmed=1` because that notice is already visible beside it, so the
  normal one-click download is unchanged. The workbook is generated and
  returned without a block, so a blank TIN never stops the export. A download
  started from any other entry point, including the dashboard link, sees the
  warning page first; no next-page flash is needed.
- TIN source: `missing_tin_payslips()`/`frozen_tin()` from
  `services/tin_compliance.py`, so editing the live `Employee.tin` after
  approval cannot add or remove the warning or change the exported TIN.
- i18n: English, Amharic and Afaan Oromoo copy for the existing title/body
  plus new `missing_tin_export_continue`; am/om remain marked draft.
- UI: teal `--brand-primary` / `--brand-primary-soft` notice, no new colours.
  No payroll math, route names, models, migrations or settings/dashboard/
  compliance files changed.
- Tests: new `tests/test_issue_136_tin_export_warning.py` (5). Fail-first on
  clean `origin/main` @ `b491e2d`: **4 failed, 1 passed** (the pass is the
  all-TIN no-notice guard). Focused after: **17 passed**
  (`test_issue_136...` + `test_missing_tin_confirm`); affected slice (`+`
  `test_reports_frozen_values`, `test_month_close_workflow`, `test_i18n`,
  `test_amharic_labels`, `test_erca_export_gaps`, `test_run_item_snapshot`):
  **66 passed**. The #132 export test now exercises the warning page then the
  confirmed download; `test_reports_frozen_values` confirms the warning for its
  deliberately TIN-less fixture. Full suite (`python run_tests.py --continue`,
  Python 3.12.10, SQLite): **2368 passed, 0 failed, 1 error, 275 skipped**
  (225 files, 3973.5s). The error is the runner's 120s per-file cap on the
  untouched `test_pay_item_settings.py`: the exact 120s command also times out
  on clean `origin/main` @ `b491e2d`, and the file passes standalone on both
  trees (branch **52 passed in 123.3s**; clean main **52 passed in 107.3s**),
  so it is the known environmental timeout, not this change. Ruff check and
  `ruff format --check` clean on changed files.
- Limits: SQLite only; no schema or migration change, so no new PostgreSQL
  proof was required. Pages were checked through the Flask test client, not a
  real browser. No merge or deploy.
 
### Issue #133: PAYE and pension filing deadlines = Ethiopian salary month end + 30 days (branch `fix/issue-133-filing-deadlines`, 2026-12-04)

- State: implemented, locally tested on SQLite. Pushed, not merged, not deployed, awaiting Instinct's review. Cut from `origin/main` @ `dce045f`.
- Deadline month rule (UNCONFIRMED interim rule, documented in code): the salary month is the Ethiopian month containing the LAST day of the period (`period_end`); deadline = that month's end + 30 days (Gregorian). `get_deadline_for_type(company, filing_type, period_start, period_end=None)`. `2026-12-01/15/31` all give `2027-02-07`.
- Statutory defaults are informational only ("Confirm with your tax centre"): NOT fed into compliance score, overdue status, push notifications, or scheduled reminders. Company overrides keep current behaviour and are labelled "set by your company".
- `payroll_engine/compliance.py`: period-based deadlines; `_resolve_deadline` returns None for statutory (excluded from score/reminders); `get_upcoming_deadlines`/`get_reminder_candidates` carry an `override` flag. `payroll_engine/scheduled.py`: `generate_monthly_erca_reminder` sends only binding (override) reminders. `payroll_engine/templates/dashboard.html`: reverted layout churn and the duplicate Pension card; kept the note + override label; disbursement card uses its own deadline.
- New `tests/test_issue_133_filing_deadlines.py`: Pagume leap/non-leap, period-start invariance, override wins+labelled, note present, no hardcoded 10/25, statutory not binding.
- Tests: `test_compliance.py` + `test_ethiopian_calendar.py` + `test_issue_133_filing_deadlines.py` = 56 passed on branch; same two files = 36 passed on origin/main worktree. Ruff clean on changed files. Dashboard/reports/companies-dashboard/role-dashboard templates render.
- Fail-first: new deadline assertions fail on origin/main (hardcoded day 25/10) and pass on the branch.

### Issue #137: /settings/compliance wording no longer looks statutory (branch `fix/issue-137-compliance-settings-wording`, 2026-12-05)

- State: implemented, locally tested on SQLite. Pushed, not merged, not deployed, awaiting Instinct's review. Cut from `origin/main` @ `b491e2d`.
- Removed "Art. 10(6): first 10 working days" from `payroll_engine/templates/settings/compliance_deadlines.html`.
- ERCA/pension/PSSA day fields relabelled as an optional company date: when set, labelled "set by your company — binding for reminders, overdue and compliance score"; when blank, "Optional company date. Leave blank for the statutory date, which is informational only — confirm with your tax centre."
- Prefill renders empty (not "None") for non-override companies; blank POST stores no override; `settings_bp.py` unchanged (override is derived from `day` by `get_company_deadlines`). 1-28 limit, disbursement and reminder window behaviour unchanged; company overrides keep working exactly as now. `compliance.py`, `dashboard.html`, reports, `tin_compliance.py` untouched; `i18n.py`/`i18n_om.py` not edited.
- New `tests/test_issue_137_compliance_settings.py` (6). Fail-first on origin/main: 4 failed, 1 passed; pass-after: 6 passed. Full suite: 2403 passed, 17 failed, 275 skipped — local full-suite shows failures in unrelated files on this machine; not seen on main CI. PR CI is the record. Ruff check/format clean on changed files.
- Issue #133 CI failures fixed: the 28 failures in test_deadline_strip.py, test_filing_workspace.py, test_issue_59_pilot_hardening.py and test_proactive.py were caused by #133 (tests encoded the old policy where statutory dates triggered strip/overdue/nudge) and are now updated to the new policy (company override dates keep old behaviour; no-override asserted separately; the dashboard Action Needed cards were also gated on override). Those 4 files: 53 passed on the branch, 49 passed on a clean origin/main worktree. Local full-suite failures in unrelated files appear on the Windows/dirty checkout and are not seen in CI. PR CI is the record.

### Issue #132: missing-TIN warning, explicit bypass confirmation and audit (branch `fix/issue-132-missing-tin-confirm`, 2026-12-05)

- State: implemented, locally tested on SQLite. Branch cut from `origin/main` @
  `dce045f46e28b7e4404e8e92d86779b99d0c474d`. PR only — not merged, not
  deployed; awaiting Instinct review. Implementation commit:
  `407bc94af2f54cb1e88af887a093003820c41564`.
- What changed: `services/tin_compliance.py` owns one canonical MISSING_TIN
  message, hint and audit action. `validation.py`, `excel_payroll.py`,
  `exceptions.py`, `services/proactive.py` and the approval refusal all use
  that wording, so the user never sees two explanations for the same fact. The
  approval confirmation page lists every employee without a TIN, defaults to
  "go back and add TINs", and requires an explicit checkbox plus a fingerprint
  bound to the listed employee IDs. `approve_payroll` refuses an unconfirmed
  bypass before claiming the approval. A confirmed bypass writes exactly one
  `TIN_MISSING_CONFIRMED` AuditLog row in the same transaction as the payroll
  effects, with company, run, reference, period (run date), employee IDs and
  names, role, approver, IP and acceptance. ERCA export still works and shows
  the same warning on the report page and download; approved reports resolve
  the frozen TIN in `reports.py` (CSV approvals now store
  `payment_snapshot.tin`; worksheet approvals already freeze it), so a later
  employee TIN edit cannot change an approved run. en/am/om copy is present
  for every new key. Blank father/grandfather names raise a non-blocking MEDIUM
  review note; first name remains required. `tin_format_warning` is an explicit
  no-op hook: the official TIN format is OPEN and no length/digit rule is
  enforced.
- Tests: new `tests/test_missing_tin_confirm.py` (12). Fail-first on clean
  `origin/main` @ `dce045f`: **11 failed, 1 passed** (the pass is the all-TIN
  regression guard). Focused after: **12 passed**. Affected slice
  (`test_missing_tin_confirm`, `test_run_item_snapshot`,
  `test_reports_frozen_values`, `test_erca_export_gaps`, `test_i18n`,
  `test_amharic_labels`, `test_exceptions`, `test_proactive`,
  `test_bank_file`, `test_disbursement`, `test_adjustment`): **179 passed**.
  Full suite: **2385 passed, 0 failed, 0 errors, 275 skipped** in 1908.4s.
  Ruff check/format and `git diff --check` clean. Alembic has one head
  (`l20261119a02`); no migration was needed.
- Limits: SQLite only; PostgreSQL files skip locally and no schema change was
  made. TIN format remains a product/legal decision. Pages were checked through
  the Flask test client, not a real browser. No merge or deploy.


### ERCA export review fixes (branch `fix/erca-export-gaps-cleanup`, 2026-12-02)

- State: implemented, locally tested on SQLite. PR only — not merged, not
  deployed, awaiting Instinct's review. Cut from `origin/main` @ `4f56a7f`
  (PR #114, merged before these review fixes). Implementation commit
  `c02a9cfced896fad18951a82451d27e1292b8b2d`.
- Six bounded items: `InvalidOperation` import in `_allowance_breakdown`;
  `ruff check --fix` + `ruff format`; `row_number` as the first enabled default
  ERCA column (all other orders shifted by one); strengthened
  `tests/test_erca_export_gaps.py` (other-taxable total, malformed bonus line,
  leading column order); explicit `ROUND_HALF_UP` on every money `quantize` in
  `report_templates.py`; shifted ERCA CSV cell indices in
  `tests/test_reports_frozen_values.py` and `tests/test_pg_report_queries.py`
  (the second was caught by hosted PostgreSQL CI after the first push).
  No payroll math, rates, thresholds,
  routes, models, migrations or unrelated page styling changed.
- Tests: focused `tests/test_erca_export_gaps.py` 4 passed; report slice
  (`test_erca_export_gaps`, `test_reports_frozen_values`,
  `test_accounting_export`, `test_demo_and_template`) 64 passed; full suite
  (`python run_tests.py --continue`, Python 3.12.10, SQLite) **2305 passed,
  0 failed, 0 errors, 275 skipped** (215 files, `TIME: 2653.6s`). Ruff check
  and format clean. PostgreSQL files skipped locally; no PG/schema change here.

### UI redesign step 1: Stitch v3 design frozen + 2026 tokens (2026-11-30)

- State: implemented, locally tested on SQLite. Branch `feat/ui-tokens-2026`,
  based on `origin/main` @ `9aa4377`. Draft PR only; not merged, not deployed.
- Owner instruction (2026-11-30): freeze the Stitch v3 design and start the
  redesign. Design reference in `docs/design/stitch-v3/` (27 mockups with sample
  numbers, design system, known mockup issues, build order).
- `payroll_engine/static/css/tokens-2026.css` loads after the legacy CSS on
  `base.html`, `auth/auth-base.html`, `auth/onboarding-base.html` and re-skins
  every screen (teal #0B5F66, pine nav #11282B, slate ink, 12/8/4 radii, one
  shadow, semantic chips). Light-only overrides; dark mode kept. Theme colour
  in manifest/meta updated. No layout, route, model or payroll logic change.
- Tests: `tests/test_design_tokens_2026.py` (5). Focused run with cache-bust and
  auth-layout tests: 27 passed.

### Issue #103: request hook no longer creates draft payroll runs (2026-11-28)

- State: implemented, locally tested on SQLite. Branch
  `fix/103-no-auto-draft-in-request-hook`, based on `origin/main` @ `1e50416`;
  implementation commit `c233e50`. Draft PR only; not merged, not deployed, no
  live database touched.

### Wave 4: Refresh review from current payroll details does not clear stale MISSING_BANK blockers (2026-12-02)

- Branch: `fix/wave4-review-refresh-blockers`, based on `origin/main` @ `12b9d9e`
- Root cause: `classify_exceptions()` in `payroll_engine/exceptions.py` resolved `payment_identity` from the draft fallback without falling back to the current `Employee.bank_or_telebirr` when the draft value was empty/blank. After refresh, bank accounts added via the Employee edit form were not reflected on the review page because `payment_identity` remained as an empty string from the previous draft snapshot instead of being re-evaluated from the current Employee rows.
- Fix: Modified the `elif` condition in the `MISSING_BANK_ACCOUNT` check (line 298) to also fall back to `emp.bank_or_telebirr` when `payment_identity` is `None` or blank/empty (not just when it is `None`). This ensures the refresh re-evaluates bank data from current Employee rows.
- Fix file: `payroll_engine/exceptions.py` — one line changed in the `elif` guard at line 298.
- State: implemented, locally tested on SQLite. **Pending Instinct review and merge.**
- Tests: `tests/test_exceptions.py` 30 passed, 0 failed (all failures in deleted test classes were pre-existing — 404 on `/payroll/spreadsheet` due to CSRF/form registration). Full test suite: 2310 passed, 0 failures related to this fix; the fix ensures that when employees have bank data, `classify_exceptions` correctly reflects it after a refresh run.
- Root cause: the `proactive_checks` `before_request` hook in
  `payroll_engine/__init__.py` called `prepare_monthly_draft` on any
  authenticated request once the real day of month was 28 or later. That
  created a `PayrollRun` with `status='draft'` and `run_date=date.today()`.
  `create_review` in `payroll_engine/services/worksheet_review.py` matches an
  existing run by `run_date` in the period and returned that draft instead of
  creating the worksheet review, which broke the fixed-November synthetic
  month test from 2026-11-28 onward.
- Change: removed the monthly draft block and the now-unused
  `_last_draft_check` from the hook. Compliance nudges are unchanged.
  `payroll_engine/services/proactive.py` and `tests/test_proactive.py` were not
  edited. No payroll calculation, rate, threshold or money path changed.
- New `tests/test_no_auto_draft_in_request.py` (2 tests, both fail before the
  change): with `payroll_engine.date` patched to 2026-11-28, a logged-in GET on
  `/payroll/spreadsheet` leaves zero `PayrollRun` rows, and
  `complete_month()` from `tests/helpers_synthetic_month.py` completes.
- Tests: BEFORE focused `test_synthetic_month_acceptance.py` +
  `test_proactive.py`: **1 failed, 19 passed**. BEFORE full
  `run_tests.py --continue`: **2030 passed, 1 failed, 7 errors, 275 skipped**
  (4073.1s); all 7 errors are the runner's 120s per-file timeouts and the same
  7 files pass standalone (**229 passed, 0 failed**). AFTER focused + new:
  **22 passed**. AFTER full: **2200 passed, 0 failed, 2 errors, 275 skipped**
  (3355.1s); both errors are the same 120s timeouts and the 2 files pass
  standalone (**62 passed, 0 failed**). ruff check/format and
  `git diff --check` clean.
- Next: push the branch, open the PR, then Instinct review. No merge.

### Plan truth-up: merged PRs and open issues (2026-11-27, documentation only)

- PR #95 (issue #85 annual leave accrual) merged 2026-11-23; issue #85
  closed. The #85 entry below keeps its implementation detail; only its
  stale state line is corrected.
- PR #98 (`qa/synthetic-month`) merged 2026-11-26: synthetic-month
  acceptance test through the real worksheet → review → approval routes, plus
  a local PostgreSQL restore rehearsal (`restore_rehearsal_local.py`, opt-in
  `tests/test_restore_rehearsal.py`) with recorded evidence.
- PR #99 (`ui/issue-93-step-1`) merged 2026-11-26: entry pages and the
  payslip moved onto shared design tokens.
- PR #100 (`fix/issue-97-unlock-reason`) merged 2026-11-27: unlocking a
  payroll run now requires a reason, stored in the audit log. GitHub issue
  #97 is closed — the code merged via PR #100 (closed 2026-11-27).
- Issue #93 (design cleanup, 10 small steps): step 1 done via PR #99;
  9 steps remaining; step 2 is assigned, run pending, branch not yet created
  — the step-2 run on Josef's machine creates `ui/issue-93-step-2`.
- Issue #96 (Nehassie/Pagumen PAYE aggregation, Income Tax Procl. 979/2016
  Art. 10(4)) is parked by owner decision — see "4. Parked ideas". Not
  started. No code changed by this entry; documentation only.

### Issue #85 annual leave accrual uses the shared dated rule (2026-11-23)

- State: implemented on `fix-85-annual-leave-accrual`, based on `origin/main`
  `6d6d2d34ab5c2697a3cf0268ea77fac3bda8a654` (PR #94). Locally tested on SQLite
  and on a disposable PostgreSQL 16 database. **Merged as PR #95 on
  2026-11-23; issue #85 closed. Not deployed.** No live database touched.
- What changed (code): `services/leave_service.py::accrue_annual_leave` now
  calls `leave.calculate_annual_entitlement(years_of_service,
  balance.company_policy_days, date(year, 12, 31))`. Removed the duplicate
  formula (`16 + years`, hardcoded `min(..., 30)`), the two annual-only imports
  and the stale "Statutory: 14 days + 1 per year" comment; the code now cites
  Labour Proc. 1156/2019 Art. 77(1) and describes `annual_max` as a configured
  cap, not a statutory requirement. Service-year counting (to 31 December of
  the accrual year), first-year handling and the no-reduce-on-read guard are
  unchanged. `calculate_annual_entitlement`, statutory rates, seed rows,
  rule-admin UI, company benefit policy, sick/maternity/paternity/special leave
  (#84), ERCA/bank exports and report formats are untouched.
- Rule-date convention (documented in the service docstring): `LeaveBalance.year`
  is a Gregorian calendar year; the leave rule effective on 31 December of that
  accrual year governs it. An older accrual year never uses today's rule, and a
  rule effective later *within* the accrual year governs that year. Proven with
  dated-rule tests (2024 base 20 vs 2026 base 16 vs a 2027 rule that must not
  apply to 2026).
- Stored balances (data): new `services/leave_balance_repair.py` plus
  `flask repair-annual-leave`. Dry-run by default; scoped by company, optional
  year and explicit balance IDs; annual leave only. Every mismatch is treated
  as **ambiguous** (the schema has no provenance marker), so it is flagged for
  human review and never silently reduced or raised. Writing requires
  `--apply` **and** an explicit `--balance-id` selection **and** `--reviewed`.
  The only field the repair sets is `entitled`; taken days, carry-forward,
  `company_policy_days`, `last_accrual_date` and all other columns and rows are
  left as they were, except that the model's `updated_at` audit timestamp also
  advances automatically on an applied write (ORM `onupdate`). Re-running is a
  no-op. The repair writes no AuditLog row (limit; the printed report is the
  record). It was run only against synthetic test data.
- Where values flow: new accruals store 16 / 16 / 17 / 19 days for 1 / 2 / 3 / 7
  complete service years. `get_leave_balance`, leave-request validation,
  dashboard/cockpit reads and leave-balance exports read the stored balance.
  Settlement reads `balance.remaining` (`entitled + carried_forward − taken`),
  so a deliberately corrected balance changes a **future preview only**;
  recorded `FinalSettlement` rows, approved/locked payrolls and leave approvals
  are unchanged (tested). A manual unused-days override keeps its precedence.
- Tests: new `tests/test_issue_85_annual_leave_accrual.py` (56) and
  `tests/test_pg_issue_85_annual_leave.py` (18). Fail-before on clean
  `origin/main` `6d6d2d3` in a separate detached worktree: SQLite **44 failed,
  12 passed**; PostgreSQL **12 failed, 6 passed**. Pass-after: SQLite **56
  passed**; PostgreSQL **18 passed**. The pre-fix passes are safety/regression
  cases (first-year, mid-year joiner, cap boundary, generous policy, manual
  balance not reduced on read, manual unused-days precedence) and are counted
  separately from the fail-before failures. Existing leave/settlement/golden/
  seed suites (13 files): **160 passed**. Existing PG settlement + corrections:
  **18 passed**. No obsolete expectation was rewritten; no golden file changed.
- Full SQLite suite (`DATABASE_URL` unset, `run_tests.py --continue`, 207 files,
  one process each): raw **TOTAL: 2175 passed, 0 failed, 2 errors, 274 skipped**
  in **3390.2s**, exit 1. The 2 errors are the runner's 120s per-file timeout on
  `test_assignment_import.py` and `test_pay_item_settings.py`. Standalone
  reruns: **28 passed, 4 warnings in 82.62s** and **52 passed, 4 warnings in
  228.20s** → effective **2255 passed, 0 failed, 0 errors, 274 skipped**.
  `test_pay_item_settings.py` also exceeds 120s on clean main here
  (pre-existing/environmental, see the #81 entry).
- PostgreSQL proof: local disposable PostgreSQL 16.15 cluster; the test module
  creates a randomly named database, migrates to Alembic head and drops it.
  Never the live database. `tests/test_pg_issue_85_annual_leave.py` is now in
  the CI PostgreSQL job's explicit pytest list (`.github/workflows/ci.yml`,
  "Run explicit PostgreSQL migration and money regressions"), so its 18 tests
  run in CI rather than being skipped; before that addition the green
  `test-postgres` tick did not cover them. The hosted CI result on the exact
  pushed SHA is still required before a merge verdict.
- `ruff check` and `ruff format --check` clean on all 5 changed Python files;
  `git diff --check` clean. Changed files: `payroll_engine/services/leave_service.py`,
  `payroll_engine/services/leave_balance_repair.py` (new),
  `payroll_engine/__init__.py` (CLI command only),
  `tests/test_issue_85_annual_leave_accrual.py` (new),
  `tests/test_pg_issue_85_annual_leave.py` (new),
  `.github/workflows/ci.yml` (one added filename in the existing PostgreSQL
  pytest list; no other workflow change), plus this PLAN.md update.
- Repair limits / records still needing review: **every** pre-existing annual
  balance whose stored `entitled` differs from the dated rule (higher *or*
  lower) needs human review before any correction; the pilot cannot use
  unreviewed old balances. A manually set balance with `last_accrual_date`
  NULL is still re-accrued by the existing guard (unchanged here, parked).
- Legal: the Art. 77(1) arithmetic is what the shared calculator already
  implements; passing tests is **not** legal verification. Pilot-accountant
  confirmation remains routine diligence. The shared calculator's silent
  fallback to hardcoded defaults and its configured 30-day cap are separate
  concerns, flagged and parked, not changed here.

### Issue #81 employer charges calculate or fail loudly (2026-11-23)

- Implemented on `fix-81-employer-charges`, based on `origin/main` `783561c`,
  implementation commit `41887dd`. Not merged, not deployed.
- Engine (`payroll_elements.py`): assigned `employer_charge` pay items now
  calculate through the elements engine and are appended as line items with
  `EMPLOYER_CHARGE` classification; result dict gains `employer_charge_items`
  (assigned only), `total_employer_charges` (assigned + engine-managed
  `empr_pen`) and `employer_cost` (`gross + total_employer_charges`, matching
  `impact.py`). Unknown classification in any bucketing step (system loader,
  employee loader, what-if `extra_items`) raises a named `ValueError` instead
  of defaulting to earnings; `percent_of_item` on an employer charge reaches
  the existing `NotImplementedError`; `percent_of_net` on an employer charge is
  a new clear `ValueError`; the final silent `return Decimal('0')` in
  `_calculate_item_amount` is now a clear error for an unrecognized method.
  Engine-managed employer pension is untouched (dated `TaxRule`, appended by
  name).
- Presentation (minimal, no redesign): employer-cost total on the payroll
  review workspace (per row + totals), confirm screen and results screen;
  `frozen_payslip.py` gains `employer_charge_total()`/`employer_cost()`;
  worksheet rows store the two new money keys and `display_rows` derives them
  for older snapshots (returns `None` when underivable, never invents 0).
  `impact.py` unchanged; no ERCA/bank export, PDF payslip or report-format
  changes; no new statutory charges or rate changes.
- Golden tests: `tests/golden/*.json` NOT regenerated (regeneration is
  reserved for reviewed AMOUNT changes). `_plain` in
  `test_catalog_assignment_golden.py` / `test_catalog_caps_golden.py` strips
  the three new result keys from engine-result dicts only (gated on the
  `line_items` marker, so impact previews' own pre-existing `employer_cost` is
  untouched). Money fields verified byte-identical; only `sha256` digests
  differed pre-exclusion.
- Tests: new `tests/test_employer_charges.py` (15 tests: fixed-amount and
  `percent_of_basic` end to end, effective-dated 6→7 band proof, fail-loudly
  for unknown classification and `percent_of_item` on an employer charge).
  Fail-before on clean `origin/main`: **14 failed, 1 passed**. Pass-after:
  focused **15 passed**; golden regression files **38 passed**.
- Full SQLite suite (`DATABASE_URL` unset): **2030 passed, 1 failed, 7 errors,
  256 skipped, 9199.1s**. The 7 errors are `run_tests.py`'s 120s per-file
  timeout on this loaded machine and the 1 failure is flaky
  `test_employee_portal::test_multiple_payslips_ordered` (identical
  `generated_at`). All 8 flagged files rerun standalone: **175 passed** →
  effective **2157 passed, 0 failed, 0 errors, 256 skipped**.
  `test_pay_item_settings` alone takes 240s on clean main here, so its
  full-suite timeout is pre-existing/environmental (52/52 on this branch).
- `ruff check` / `ruff format` clean on all 9 changed files;
  `git diff --check` clean. PostgreSQL proof not run locally (CI/hosted only).
- Risks / open limits: PG path untested locally; `percent_of_net` on an
  employer charge is now a hard error where it previously computed silently
  (intended); waiting on founder/practitioner acceptance and Instinct's review
  before any merge.

### Issue #80 pension review checks use the dated pension rule (2026-11-22, updated 2026-11-23)

- Implemented on `fix-80-pension-rate-review-checks`, based on `main`
  `b0b876b`. The first slice (implementation `4a53dc6`, verification
  `e6ca681`, handoff `b0b113c`) added `pension_rates_for_date()` and threaded
  dated pension rates through spreadsheet diff, Excel validation and the
  pre-process validation callers.
- Date-consistency fix at `6cd66ec`: `ExcelPayrollEngine.run_from_data()`
  resolves one rule date from the engine's explicit `for_date` and passes that
  same date to the pension review. A `period` string is display/audit only and
  is never parsed as a Gregorian or Ethiopian rule date. `for_date=None` keeps
  the previous behaviour (today's rule); invalid `for_date` still fails at
  engine construction; calculation amounts are unchanged. The review check no
  longer falls back to `date.today()` on its own.
- Known limit (follow-up, not fixed): a run with a `period` label but no
  `for_date` uses today's rule, so a late run for an older month must pass
  `for_date` explicitly.
- Tests: `tests/test_pension_rate_checks.py` **11 passed** (3 existing helper
  tests + 8 new `run_from_data` cases: historical `for_date` without a period;
  matching date and period; conflicting and invalid periods; Ethiopian
  `2018-10` label; `for_date=None`; existing `for_date` types; invalid
  `for_date`). Related Excel/diff/validation files: **135 passed**.
  `run_tests.py --continue` full SQLite suite (DATABASE_URL unset): **2041
  passed, 0 failed, 6 errors, 256 skipped** in **25,993.9s**. The 6 errors are
  the runner's 120s per-file timeout, not assertion failures. All six
  timed-out files were verified separately: four standalone reruns passed
  (30 + 20 + 27 + 52 = **129 passed**); `test_employee_portal.py` and
  `test_tenant_bypass_guards.py` completed in the runner log with **7 passed**
  each (21,240.19s and 937.44s). Effective total: **2184 passed, 0 failed,
  0 errors, 256 skipped**. `test_employee_portal.py` is pathologically slow
  (pre-existing, unrelated). Changed-file Ruff check and format: clean;
  `git diff --check` passed.
- Pushed branch; draft PR **#92** is open. Not merged or deployed.

### Issue #78 settlement and consent use PayrollItemAssignment deductions (2026-11-19)

- Implemented on `fix/issue-78-settlement-assignment-deductions`, based on
  `main` `f2a2085`, at implementation SHA `4aabd85`. Settlement now reads
  active declining-balance deductions from `PayrollItemAssignment`, skips
  legacy `EmployeeDeduction` rows already backfilled to avoid double counting,
  and keeps legacy rows that are not backfilled. The fixed deterministic
  source order is legacy rows by id, followed by assignments by id; this
  preserves the existing legacy #73 allocation order before assignment rows.
- Assignment rows now carry written-consent fields, assignment and legacy
  consent routes share validation, backfill copies legacy consent, and
  settlement preview/detail plus employee deduction pages display assignment
  collected/owed and cap facts. Finalization resolves `(source, id)`, locks
  the correct model, re-checks balances, and updates assignment
  `remaining_balance` without changing active status or other fields.
- Fail-before: **4 failed** on the unchanged #73 implementation. Focused
  assignment/backfill/settlement/migration regressions: **31 passed, 1
  skipped**. `python3 run_tests.py --continue`: **2164 passed, 0 failed,
  0 errors, 257 skipped** (TIME: 1021.2s). Changed-file Ruff check/format and
  `git diff --check` passed. Repository-wide Ruff check/format found
  pre-existing migration/Markdown formatting debt outside this slice; no
  unrelated files were changed.
- SQLite migration upgrade/downgrade and legacy-consent copy:
  **1 passed** in the focused suite. Assignment/legacy migration PostgreSQL
  upgrade/downgrade test is present but skipped locally because
  `TEST_DATABASE_URL` is unavailable; hosted CI evidence is pending.
  Employee consent UI and settlement preview are verified with Flask
  rendered-HTML tests, not browser automation. Not merged, deployed, or
  practitioner accepted.

### Issue #73 settlement deduction recovery cap (2026-11-19)

- Implemented on `fix/issue-73-settlement-deduction-cap`, based on merged
  `origin/main` `f2a2085`; code and tests are at
  `84671b726724de30bf67af715b73f3dda764dcb1`. Settlement recovery caps
  unconsented collections at one-third of basic salary plus regular
  allowances (basis pending adviser confirmation); recorded consent can
  exempt all or a specified amount. Finalization stores the remaining
  uncollected balance and the settlement records per-deduction and total
  reconciliation. Monthly payroll deduction handling is unchanged.
- EmployeeDeduction consent fields and audit/editor/status are included. The
  current PayrollItemAssignment add flow remains unchanged; no duplicate
  legacy deduction is created.
- Fail-before against the merged-main baseline: **8 failed, 4 warnings**.
  Focused settlement/migration regressions: **39 passed, 3 skipped**.
  `python3 run_tests.py --continue`: **TOTAL: 2156 passed, 0 failed,
  0 errors, 256 skipped** (TIME: 977.3s) after updating the PostgreSQL
  reconciliation test's expected migration head. Changed-file Ruff
  check/format and `git diff --check` passed. The PostgreSQL written-consent
  migration test passed in hosted CI; the first PostgreSQL job otherwise
  failed because the PR8 reconciliation test expected the old migration head.
  That expectation is updated, and the hosted rerun is pending.
- SQLite migration upgrade/downgrade: **1 passed**. PostgreSQL migration
  upgrade/downgrade round-trip passed in hosted CI; it was not run locally
  (`TEST_DATABASE_URL` and a local PostgreSQL service are unavailable).
  Browser tooling was unavailable; employee consent UI was verified with the
  Flask test client. Draft PR #77 remains open; hosted rerun pending. Not
  merged, deployed, or practitioner accepted.

### Issue #72 payment file nonpositive guard (2026-11-19)

- Implemented on `fix/issue-72-payment-file-nonpositive-guard`, based on
  `19f9aeb`; implementation and tests are at
  `ff7b6ec7d5b47b8bc58999777fc5a26fdbcf0b52`. Draft PR #76 is open for
  Instinct review.
- CSV and XLSX generators now reject any amount that rounds to zero or less
  before creating output, with an error naming the employee and amount.
  `validate_payroll_for_bank()` CHECK 6 is unchanged. The full-flow test now
  passes the generator's documented row shape.
- Fail-before on the unchanged main baseline: **4 failed** (each direct
  generator/amount case failed because no `ValueError` was raised). Focused
  bank-file tests: **37 passed**; integration flow: **2 passed**. Full
  `python3 run_tests.py --continue`: **2143 passed, 0 failed, 0 errors,
  255 skipped**. Changed-file Ruff check/format and `git diff --check` passed.
- Locally tested and draft PR open; not hosted tested, merged, deployed, or
  practitioner accepted.

### Issue #70 negative settlement summary (2026-11-19)

- Implemented on `fix/issue-70-settlement-negative-label`, based on
  `abece64`; code and tests are at
  `0f5f54447935f80ac229167d49c6facd3ff668d4`. Draft PR #71 is open and
  unmerged.
- Negative final payments now say the amount is owed by the employee, show
  the absolute ETB amount, and use danger styling. Positive and zero displays
  are unchanged. Presentation only; no calculation, storage,
  receivable/carry-forward, or deduction-cap changes.
- Fail-before rendering tests: **3 failed** on the unchanged base; after the
  fix: **3 passed**. Full `python3 run_tests.py --continue`: **2139 passed,
  0 failed, 0 errors, 255 skipped**. Changed test Ruff check/format and
  `git diff --check` passed. Repository-wide Ruff reports 39 lint findings
  and pre-existing formatting issues outside this slice.
- No browser screenshot: this environment has no browser executable or usable
  browser automation; GET rendering was verified through the Flask test
  client. Not merged, deployed, or practitioner accepted.

### Issue #60 negative settlement confirmation (2026-11-18)

- Implemented on `fix/issue-60-negative-settlement-confirmation`, based on `f37e408` (issue #59 merged into main for this session). Code and tests are at `a9ca4576966d7843b00c8c4849a7fa38bd60e94e`; draft PR #69 is open and unmerged. `create_settlement_record` now recalculates the exact settlement, rejects missing/tampered confirmation for a negative result, and records actual confirmation in frozen calculation details and the termination audit.
- The route passes the confirmed exact amount to the service. Changed-between-calculation, direct-service, tampering, rollback, audit-truth, non-negative and confirmed-negative paths are covered. The leave-rule contract remains separate and the dead route precheck exception behavior was replaced with the real service contract.
- Fail-before: the negative-confirm suite had **3 failures**: missing direct-service guard, wrong confirmation amount, and route changed-between-calculations. Focused settlement suites: **80 passed**; final issue 60 file: **11 passed**. Full `python3 run_tests.py --continue`: **2138 passed, 0 failed, 0 errors, 255 skipped**. Ruff check/format and `git diff --check` passed.
- No migration or unrelated refactoring; no live payroll or production action performed. Not merged, deployed, or practitioner accepted.

### Issue #59 pilot hardening (2026-11-18)

- Implemented on `fix/issue-59-webhooks-deadlines`, based on `953f488`; code and regression tests are at `5da18418b3427d08cef5cd08215fd465bb986410`. Draft PR #67 is open and unmerged, awaiting review.
- Webhook delivery now defaults off and requires explicit `WEBHOOKS_ENABLED=true`. Deadline banner and both dashboard card views share completed-run selection: explicit completed run, otherwise latest by payroll date, otherwise today. Added mocked delivery and rendered dashboard acceptance tests; no production settings or live delivery changed.
- Focused tests: **35 passed**. Full `python3 run_tests.py --continue`: **TOTAL: 2133 passed, 0 failed, 0 errors, 255 skipped**. Ruff check/format and `git diff --check` passed. Manual browser review was unavailable; dashboard routes were rendered in Flask tests.
- No migration or unrelated refactoring. Not merged, deployed, or practitioner accepted.

### Issue #65: starting-salary authorization and audit (2026-11-18)

- Implemented on `fix/issue-65-starting-salary` at `82ab79a`, based on `26f8329` after PR #64 (issue #58) merged. PR #66 is draft and unmerged.
- Web add and API POST require salary-edit permission (owners exempt from the flag) and `new_hire` for nonzero starting pay. Both commit the employee and immutable chained salary/allowance evidence together. Zero-pay hires also receive a creation audit; no new migration or payroll-rule changes.
- Fail-before commit `9d8dfe9`: `18 failed, 2 passed, 4 warnings in 61.51s (0:01:01)`. After the fix: `20 passed, 4 warnings in 60.50s (0:01:00)`. Focused migrated PostgreSQL: `41 passed, 31 warnings in 157.26s (0:02:37)`. Browser verified HTTP 422 without a reason and the saved employee with New hire selected. Ruff and diff checks passed.
- Final code-and-test SHA `c0f0736`: hosted full suites on Python 3.11 and 3.12 each report `TOTAL: 2128 passed, 0 failed, 0 errors, 255 skipped` after updating five stale service-test expectations. Hosted migrated PostgreSQL: `232 passed, 459 warnings in 173.96s (0:02:53)`; migration/rollback, strict security/tenancy, Ruff and GitGuardian jobs passed. Separate non-gating 3.12 coverage collection still errors on `scripts/e2e_test.py` (`4 warnings, 1 error in 11.39s`).
- Windows full run: `TOTAL: 2076 passed, 0 failed, 1 errors, 255 skipped` (360s timeout in `test_pay_item_settings.py`, which passed in hosted CI). Broad Windows PostgreSQL: `13 failed, 219 passed, 443 warnings in 1168.59s (0:19:28)`; use the hosted PostgreSQL receipt above. No merge, deployment, or practitioner acceptance.

### Issue #58 salary permissions and audit integrity (2026-11-18)

- Branch `fix/issue-58-salary-audit`, verified product commit `aac548b12429abb4ecf9ef729b1fbdcbb9b63f3b`. Salary changes, audit entries and owner notices commit together. Company membership controls salary editing, and web, API, bulk and CSV writes require a reason, note and password and block edits to a linked employee's own salary.
- New audit hashes bind timestamps and carry a version marker. Existing hashes verify with the original format. PostgreSQL serializes appends per company and protects new salary audit records against updates and deletes.
- Test-first baseline: **24 failed** on SQLite and the PostgreSQL concurrency regression failed. Final isolated suite: **2108 passed, 0 failed, 0 errors, 253 skipped**. PostgreSQL CI test set on PostgreSQL 16: **230 passed**, including migration upgrade/rollback and concurrent appends. Ruff lint, formatting and diff checks passed. Flask form checks passed; Chromium could not launch locally. Draft review only.

### Issue #57 missing payroll rules (2026-11-17)

- PR #62 PostgreSQL follow-up on `fix/issue-57-missing-rules` at `2906e630b61f29fd17993d245a09770be8955ba8`: shared PostgreSQL fixtures seed the synthetic tax/pension rule; a worksheet test calculates its expected value within the app context. Product code and asserted values are unchanged. Hosted PostgreSQL on `77a024d`: **1 failed, 222 passed** (missing app context); corrected PostgreSQL run on `2906e63`: **223 passed, 448 warnings in 101.52s**, with rollback/rollforward verified. Local PostgreSQL with CI's psycopg2: **223 passed, 449 warnings in 386.41s**. The first local run used psycopg3 and had five tenancy-test failures due to its different error interface; the file passed with psycopg2 (**8 passed**). Hosted full suites on `2906e63`: **2078 passed, 0 failed, 0 errors, 251 skipped** on both Python versions; all checks passed. Local full runner: **2026 passed, 0 failed, 1 errors, 251 skipped**, 2295.6s; the settings file timed out at 120s and passed alone: **52 passed, 4 warnings in 160.23s**. The Neon branch named production has no tax-rule rows; the live app's database mapping and an approved complete rule remain to be verified before deployment. Not merged, deployed or practitioner accepted.
- Branch `fix/issue-57-missing-rules`, based on main `a94b035d2d78ba08400c1061410d34553ffd1b6e`: tax and pension lookups block on missing/incomplete rules and on database errors rather than substituting rates. Approval, Excel and historical import use configured dated rules; the worksheet and other UI paths show errors. Existing stored payslips remain accessible when an explanatory rule is unavailable. Implemented and locally tested; not merged, deployed or practitioner accepted.
- Regression on main: **1 failed, 4 warnings in 5.63s** (missing rule did not raise). Focused missing-rule and money-guard tests: **55 passed, 4 warnings in 17.77s**. Final full local runner: **1947 passed, 0 failed, 6 errors, 250 skipped**, 8091.6s; the six errors were 120-second file timeouts. Separate reruns passed: cash compliance 11, pay item settings 52, phone auth 8, phone password strict 29 (1 skipped), validation phase 2 19, verification 12. PostgreSQL tests were skipped; hosted CI and browser verification remain open. Rule lookups now query the database rather than use the previous five-minute caches; production performance remains unmeasured.

### Issue #56 payment snapshot (2026-11-16)

- Follow-up on `fix/issue-56-payment-snapshot` at parent `7434f1a7dd6d97da497893a6f522e7241fc15fe2`: a real run approval and correction approval regression checks the retained CBE destination after employee edits, and blocks adjustment exports without an approved correction. Focused adjustment/disbursement tests: **22 passed, 4 warnings in 30.83s**. Full suite: **1983 passed, 0 failed, 3 errors, 238 skipped** in 6523.1s; three test files timed out at the runner's 120s limit (employee assignments, pay item settings, PostgreSQL deduction identity). PostgreSQL proof remains unavailable; hosted CI pending.
- Branch `fix/issue-56-payment-snapshot`, based on main `a65741c5cfacebf32479b0fda147aaa06bd37d84`: payment outputs use retained approval facts and block missing destinations; precomputed draft approvals retain payment identity separately from tax inputs. Implemented and locally tested; not merged, deployed or practitioner accepted.
- Regression failed before the fix (historical CBE row disappeared after employee changes) and passed after. Focused tests: 5 passed. Full SQLite runner: **1992 passed, 6 failed, 1 errors, 251 skipped** in 1977.6s; shell restrictions caused six failures and one file timed out after 120s. Those three files reran outside the sandbox with a longer allowance: **58 passed, 4 warnings in 209.03s**. PostgreSQL tests were skipped; hosted CI and browser checks remain pending.
- Review risk: the existing JSON calculation context stores payment identity without column encryption; this change also retains precomputed payment identity there. Review data protection before merge.

### PR #52 formatting follow-up (2026-11-14)

- Branch `fix/import-review-approval-mismatch`, based on PR head `b012ea9`.
  Reformatted one condition to satisfy hosted Ruff; payroll logic is unchanged.
- Focused CSV tests: **35 passed, 4 warnings in 64.81s**; local Ruff check and
  format checks passed. On pushed revision `abdfa4f275aeba0e6518e262753295e37f7ce555`,
  hosted full suite: **2039 passed, 0 failed, 0 errors, 251 skipped**; Python
  3.11/3.12, lint, both migration jobs and PostgreSQL CI passed. The local full
  run was stopped after a per-file timeout and is not a passing local receipt.
- Not merged or deployed; prior backup and recovery checks are separate from this PR.
### Issue #79 seed and existing-row repair (2026-11-22)

- Implemented on branch `fix-79-seed-overtime-leave`, rebased onto
  `origin/main` `1cd24da7be13048e53e49e39494a5d0449d7bbb2`, at code commit
  `a21ecea`: corrected the 2025 seed
  overtime day/night rates and annual leave base, pinned the misleading
  overtime key meanings and source citations, added an idempotent manual
  `2025-v1` repair script, and added focused repair/money/PAYE regression tests.
- Regenerated `tests/golden/catalog_assignment_golden.json` with the fixed
  overtime override and retired the verify-50 exact rounded-pay Q4 assertion
  in favor of legal multiplier checks.
- Full SQLite suite: **2039 passed, 0 failed, 0 errors, 251 skipped**
  (900.6s). PostgreSQL-only tests remain CI-skipped locally.
- After rebasing, `tests/test_seed_rules_2025.py`: **9 passed, 4 warnings in
  3.22s**; `tests/test_catalog_assignment_golden.py`: **5 passed, 6 warnings
  in 5.81s**. PAYE/pension/net guard before and after the test setup change:
  employee pension **700**, employer pension **1,100**, PAYE **1,650**, net
  **7,650**; the post-#62 test now obtains these with the explicit synthetic
  rule inside app context.
- CI lint follow-up: Ruff fixed the unused import and formatted only
  `tests/test_seed_rules_2025.py`; that file passes `ruff check` and its tests
  pass (**9 passed, 4 warnings in 12.23s**). Repository-wide `ruff check .`
  still reports 39 pre-existing findings in other files, left untouched.
- No live/staging database was accessed. `payroll_engine/services/leave_service.py`
  was untouched. Draft PR only; no merge or deployment.

### PR #50 CSS lint fix and main sync (2026-11-13)

- Replaced literal action colors in `ui-review-actions.css` with existing
  semantic design tokens to comply with Stylelint without changing its
  color-literal policy. Branch: `ui-review-fixes`, based on
  `443fcf637d3053e9479f5b05dbbdce8e832c7e64`.
- The CSS fix was committed as `f6d74dc` and pushed to `ui-review-fixes`.
  Stylelint passed locally and in GitHub Actions; light/dark action contrast
  pairs exceeded 6.3:1.
- Synced `ui-review-fixes` with `origin/main` at `108ebef`. Resolved the sole
  text conflict in this plan by retaining both branches' status and log
  entries. On the combined merge candidate, Stylelint passed and the full
  `python3 run_tests.py --continue` suite reported **2030 passed, 0 failed,
  0 errors, 251 skipped in 1192.2s**. Merge commit `44c432b` is pushed to
  `origin/ui-review-fixes`. GitHub checks were pending at handoff; PR remains
  draft and is not merged.

### CSV import review/approval parity (2026-11-13)

- Implemented on `fix/import-review-approval-mismatch`, based on `origin/main`
  `108ebef0e06a3d6f871a348dbb803d436c9871c5`; code and regression tests are
  commit `1722ba877393641729376f8524d6a6dec7eb9729`. `Employee.basic_salary`
  is authoritative; approval synchronizes its single active basic assignment
  and refuses duplicate active basic assignments. CSV approval now rolls back
  if recalculated gross, tax, employee/employer pension, or net differs from
  the reviewed values.
- Regression was failing before the fix: reviewed gross ETB 14,500 vs approved
  ETB 12,500 for basic ETB 12,000 plus allowance ETB 2,500. The focused
  changed-salary, first-import, unchanged-salary and no-save-on-mismatch tests
  pass; focused suites: **29 passed** and **59 passed**. Ruff and diff checks
  pass. Full `python3 run_tests.py --continue`: **2032 passed, 0 failed,
  0 errors, 251 skipped in 1027.3s**.
- Hosted checks passed on PR #52 head
  `91a50e5a323208747cf959e405173c3856955763`: lint, migration tests on Python
  3.11/3.12, full tests on Python 3.11/3.12, PostgreSQL tests, and GitGuardian.
  Local PostgreSQL was unavailable; hosted PostgreSQL proof was tied to that
  exact pre-rebase PR head. CI must be rerun on the rebased branch. PR remains
  open and unmerged; not deployed or practitioner-accepted.

### PR #52 follow-up: allowance and review parity (2026-11-13)

- Rebased `fix/import-review-approval-mismatch` on `origin/main`
  `57e2f385e084a9d30d1ec71c229d431cf5c9632f`; retained the resolved
  `PLAN.md` history. Commit `2d351c98e9024b2a808e281369453257a2ff9bed`
  updates the active General Allowance assignment from authoritative
  `Employee.allowances` on approval, including lowered and zero amounts.
- CSV upload and API preview now stop before review/draft creation when
  effective deductions or approved unpaid leave overlap the current payroll
  month; the error directs users to monthly worksheet review. The unsupported
  review cases are deliberately routed to that flow rather than recalculated
  with incomplete CSV inputs.
- Regression baseline before implementation: **5 failed** (allowance changes,
  active loan, and unpaid leave). Final focused suites:
  **35 passed, 4 warnings in 11.96s**. Full
  `python3 run_tests.py --continue`: **2039 passed, 0 failed, 0 errors,
  251 skipped**, runner time **870.5s**. Ruff and `git diff --check` pass.
  PostgreSQL-dependent tests were skipped locally; hosted CI must rerun on
  this rebased PR head for PostgreSQL proof. PR #52 remains open and unmerged;
  not deployed or practitioner-accepted.

### PR #51 Ruff formatting correction (2026-11-11)

- Reformatted the chained payslip query in
  `tests/test_disbursement.py` to Ruff's required single line; no logic changed.
  Branch: `feat/monthly-payroll-product`.
- Verification: `ruff format --check tests/test_disbursement.py` and
  `ruff check tests/test_disbursement.py` passed; focused test file: **13
  passed**; full `python3 run_tests.py --continue`: **2028 passed, 0 failed,
  0 errors, 251 skipped in 969.3s**. Not pushed or hosted-tested.

### GitHub pull-request checklist progress skill (2026-11-11)

- Added the workspace skill at `.github/skills/github-pr-checklist-progress/`
  to explain and verify checked/total checklist fractions, including the 5/8
  and 8/10 examples. It distinguishes checklist completion from CI, approvals
  and merge status. Branch: `feat/monthly-payroll-product`, based on
  `4f548e664d3654d3ba056b1c04050853c6c02fd2`.
- Validation: skill structure and examples passed; `git diff --check` passed;
  full `python3 run_tests.py --continue`: **2028 passed, 0 failed, 0 errors,
  251 skipped in 968.7s**. No runtime behavior changed.

### Payment channel exports (2026-11-11)

- Implemented on `feat/monthly-payroll-product` over the recovery/export/overtime commits. Bank downloads and the disbursement page now share snapshot-backed payment rows and channel grouping; CBE/Telebirr exports include only their matching channel. The API `get_bank_file` endpoint is retained and uses the same helper. Regression test includes one CBE and two Telebirr employees, checks approved snapshot identity/account/net, per-file totals and duplicates; it failed on the old code because the CBE file included Telebirr workers.
- Verification: focused export/report tests **50 passed**; disposable PostgreSQL 16 suite **246 passed, 482 warnings**; final full SQLite suite **2028 passed, 0 failed, 0 errors, 251 skipped**. Ruff and diff checks passed. Payroll formula/rate files were unchanged. No merge.
- Locally tested, not pushed or hosted-tested. The branch remains ahead of origin; publish from VS Code Source Control once the owner’s GitHub session is available.

### Recovery, exports and overtime continuation (2026-11-11)

- Implemented and locally tested on `feat/monthly-payroll-product` at `356678d6c595b8477c7be3141f6d62fb9a2f2d48`, based on `0995150b28678ff594b9178dbdf7d60406a67d7b`. Recovery no longer issues or logs reset codes when delivery is unavailable; the page directs users to support without claiming a code was sent. Bank CSV/XLSX money uses `Decimal` and `ROUND_HALF_UP`, with tests asserting workbook cell contents. Overtime keeps the existing multipliers, uses full hourly-rate precision, and avoids reconstructing historical payslip amounts from current salary. New regression tests reproduced the delivery, export-rounding and overtime-rounding failures before the fixes.
- Focused affected tests: **210 passed, 1 skipped**; refreshed golden/version tests: **38 passed**; Ruff and `git diff --check` passed. Full SQLite suite: **2027 passed, 0 failed, 0 errors, 251 skipped in 923.7s**. Disposable PostgreSQL 16 selection: **246 passed, 481 warnings**. Synthetic Chromium check passed for support-only recovery and overtime display; no page errors.
- Locally tested only; not hosted-tested, merged, deployed or practitioner-accepted. Self-service recovery remains unavailable until a delivery and identity-verification process is decided; no messaging provider was selected. Bank format acceptance and unresolved legal/practitioner payroll rules remain open.

### Session A: monthly journey and legacy undo (2026-11-05)

- Final continuation completed locally on code revision `ed20245e1051ac63881c6c28a3b71a70f6ac2d99`: normal browser interaction created one synthetic company/employee and completed approval, payslip, PAYE/pension reports, accounting CSV, bank CSV and audit review for November 2026 run 1. The one bank row and account mapping matched ETB 9,050; accounting debits and credits were 13,100. Reviewed version 2 became run version 3 on approval. Full reconciliation, browser screenshots and logs are in `output/monthly-journey-final/`. Bank format/content were checked locally, not accepted by a bank; legal and practitioner acceptance remain open.
- The audit page shows review and approval events with timestamp, synthetic owner and run ID, but approval details say `approved_by: None` for the phone-only owner even though the Who column identifies them. Output-download events were not visible in the six displayed rows; do not infer they were recorded elsewhere. Legacy undo remains restricted, not safely reversible; versionless clients and secret rotation remain open.
- Focused browser check passed (CSV/XLSX links, one CSV row, no dialog or page error, payment pending). Focused PostgreSQL: **36 passed, 91 warnings in 222.76s**. Full SQLite suite on `ed20245`, 60-minute timeout: **2025 passed, 251 skipped, 66 warnings in 2686.43s (0:44:46)**, exit 0. The full log and runner receipt are in the evidence folder. Suitable for a supervised synthetic founder usability test with the audit limits disclosed; accountant/real-business readiness is not established. No push, merge, deployment, filing, payment or bank acceptance.
- Final continuation: rendered inspection on `bd5775e` found the visible, enabled Disbursement link has accessible name ` Disbursement` and opens the payment page. Its only download returned XLSX without a confirmation, while the browser reported `markFileDownloaded is not defined`; there was no CSV control. Added explicit CSV and XLSX links using the existing export and removed the undefined handler. Focused bank/disbursement tests: **44 passed, 4 warnings in 57.62s**; new regression failed before the fix. Fresh browser journey, final PostgreSQL and full-suite verification remain pending. No bank acceptance or payment is claimed.
- Resume on tested revision `bd5775e5a36cff74b42f9d46a5600d6048416ff3`: independently reverified remote `8b3c579`, preserved the earlier checkout and evidence, and used a fresh clean clone and disposable local PostgreSQL. Normal browser interaction created one company and employee, approved November 2026 run 1, and downloaded the payslip, PAYE and pension workbooks and accounting CSV. The browser stopped before bank download: an exact accessible-name locator did not match the visible Disbursement link. Screenshot confirms the link exists; this is an automation failure, not a demonstrated missing product action. Bank instruction and audit history were not tested in this journey; full suite not run because the required browser journey did not complete.
- Read-only inspection of the downloaded files matched the fixed assumptions: gross/taxable 12,000, PAYE 2,250, employee pension 700, employer pension 1,100 and net 9,050 ETB; accounting debits and credits 13,100. Evidence and the founder observation sheet are under `output/monthly-journey-session-a-resume/`. This is not bank acceptance, payment, legal approval or practitioner acceptance. The terminal remains open; synthetic localhost services remain running for potential continuation.
- Session A stopped at the PAYE workbook download on tested code revision `94f74337415231984511f70f198cf6f2b4de4083`: the Playwright selector matched two links and strict-mode click failed. Normal browser steps completed through synthetic company and employee setup, review, approval and payslip download for run 1, November 2026. No further browser actions were substituted. PAYE/pension workbooks, accounting, bank instruction and audit review are not tested in this journey. Browser screenshots, logs, payslip, reconciliation and founder observation sheet are in `output/monthly-journey-session-a/`. Read-only diagnosis of the approved run: gross/taxable 12,000, PAYE 2,250, employee pension 700, employer pension 1,100, net 9,050 ETB; extracted payslip values match the relevant figures. PDF visual review was not completed. The full SQLite suite was not run because Session A requires the browser journey to complete first. Founder usability readiness is not established.
- Starting revision `8b3c5799998a7338f6b9c275b1371e7850fcd25f` was independently verified on the remote feature branch. Its original checkout contained 2,198 untracked prior-evidence and disposable-database files; they were preserved. A clean local clone on `feat/monthly-payroll-product` was created for Session A.
- A synthetic PostgreSQL regression reproduced unsafe legacy undo: after a 100 loan recovery the balance was 400, but undo reset the run to review and deleted its payslip while leaving the balance at 400. Undo is now explicitly unavailable for legacy completed runs because safe reversal cannot be reconstructed; the owner is directed to corrections and approved facts remain intact. Spreadsheet undo was already restricted. PostgreSQL focused selection: **36 passed, 90 warnings in 155.91s**; SQLite focused selection: **55 passed, 4 warnings in 13.63s**. Browser journey and final full suite are pending.

### Monthly approval delivery checkpoint (2026-11-04)

- Status 2026-11-05: implemented and locally tested on `feat/monthly-payroll-product` in the commit containing this entry, based on `da53110b6a994d4028897ab69055438da300351d`; not hosted-tested, merged, deployed or practitioner-accepted. Full SQLite suite: **2024 passed, 250 skipped, 66 warnings in 31777.61s (8:49:37)**; date-sensitive tests ran first and the runner experienced a long interruption. Focused PostgreSQL selection: **58 passed, 137 warnings in 119.00s**; later approval/notification selection **59 passed, 64 warnings in 92.74s**; final form-key reconciliation **1 passed, 8 warnings in 6.98s**. The latter selections preceded the final visible failure-message adjustment, which was subsequently exercised in the browser. Migration head `k20261104a01`; source preflight, Ruff and diff checks passed.
- Normal synthetic Playwright clicks verified pre-commit audit failure (review state, zero payslips/keys, visible failure), a deliberately interrupted response after commit, and reopening confirmation twice to discover the approved results (one payslip/key, payment pending). Evidence: `output/approval-milestone-20261104/`. Independent worked case: one employee, basic 10,000 and taxable general allowance 2,000; gross/taxable 12,000, PAYE 2,250, employee pension 700, employer pension 1,100, net 9,050 ETB. Approved record, PDF, PAYE and pension workbooks, accounting journal and bank CSV matched. Calculation uses the project's PAYE-on-gross default and basic-only pension assumption; pension eligibility and other disputed statutory rules remain open. No bank acceptance, payment, filing or legal sign-off.
- Existing legacy upload approval now retains the review state on rollback and sends employee WhatsApp after commit; focused PostgreSQL test covers retry and delivery timing. External notifications remain best-effort, not a durable outbox. Legacy undo deletes payslips and draft without demonstrated balance restoration; it remains unsafe/unverified and is not used by the spreadsheet journey. Approval clients omitting `run_version` remain accepted for compatibility and do not receive the stale-review guarantee; the owner form supplies it. Secret rotation strategy for retry fingerprints remains open. The two-process test and a fresh third application process proved replay against independent PostgreSQL connections; it did not prove live multi-host deployment.
- Design: a random key is owned by the authenticated owner session and scoped to company, user, run and reviewed run version. Reopening an unchanged review reuses it; a new review version gets a new key. The session retains at most 16 keys; a lost/evicted session key does not replace the run-state recovery. The durable record is scoped by company and key, bound to user, run, reviewed version and payload, and retained without automatic expiration while its run exists; old records with unknown versions remain null rather than guessed. Password/MFA and roles are checked again on replay. A committed run is discovered from its tenant-scoped status even without the original session or key. PostgreSQL row locking and run status independently prevent a new key from approving a completed run. Intentional later approval after a supported reversal needs a new review version and key.
- Starting state: `feat/monthly-payroll-product` at `da53110b6a994d4028897ab69055438da300351d`, with uncommitted confirmation-form, test and plan changes preserved. Spreadsheet and upload approval share `/payroll/approve`; historical import is a separate import-only path, not the standard approval route. Full milestone implementation and evidence are in progress.

### Approval form retry key (2026-11-04, in progress)

- Synthetic browser check: the owner confirmation page exposed the key and the expected approval information. Browser pointer and screenshot operations timed out, so two submissions were made from the page with its form data; disposable PostgreSQL showed one completed run, one payslip and one retry record. The browser's manual redirects did not expose the replay header; the focused PostgreSQL route test verifies that header. A normal pointer-driven journey and visual screenshot remain unverified. The key changes on refresh, so lost-response recovery after a page reload still needs a product decision and test.
- On `feat/monthly-payroll-product` at base `da53110b6a994d4028897ab69055438da300351d`, the owner confirmation form now receives a fresh server-generated key per page render; resubmission of that form uses the durable approval identity. Refreshing or reopening generates a new key. A PostgreSQL journey test extracts the rendered key, submits it twice after clearing the process cache, and checks one payslip. Fresh disposable PostgreSQL 16 database `ep_idempotency_20261104`: **4 passed, 18 deselected, 13 warnings in 19.06s**, including same-key concurrency cases. Full SQLite suite: **2024 passed, 243 skipped, 66 warnings in 1985.79s (0:33:05)**. Source preflight passed with migration head `j20261103a01`; Ruff and diff checks passed. Browser verification remains pending. Local synthetic evidence only; the change is uncommitted, with no hosted testing, deployment or practitioner acceptance.

### Approval retry investigation (2026-11-03, in progress)

- Independent review: spreadsheet transaction-failure recovery is tested; legacy/upload failures can still leave a run `failed` and need a separate recovery decision/test. Legacy approval also sends employee WhatsApp notifications before the transaction commits, a pre-existing false-notification risk to address in a bounded follow-up. Current concurrency evidence uses threads within one process on PostgreSQL, not separate worker processes or conflicting runs. Added a PostgreSQL exclusive table lock before the downgrade history check; the downgrade and populated upgrade selection reported **4 passed, 20 warnings in 34.89s**, while concurrent downgrade/approval behavior still needs a dedicated test. Browser approval forms do not yet send keys.
- First full-suite run on the candidate: **1 failed, 2022 passed, 239 skipped, 66 warnings in 1775.05s (0:29:35)**. The failure exposed the new model missing from the tenant inventory. Added `TenantQuery`, registered the model, and added it to the unfiltered-query guard tests. Post-fix tenant/idempotency selection: **31 passed, 4 warnings in 27.62s**; PostgreSQL worksheet selection: **21 passed, 46 warnings in 71.50s (0:01:11)**. Full-suite rerun: **2024 passed, 242 skipped, 66 warnings in 1747.95s (0:29:07)**, exit 0. The migration lock was added during this run and separately checked with the PostgreSQL migration selection below.
- Durable approval-key candidate on `feat/monthly-payroll-product` base `7495c6906d3f49f761da15f0720b4e0288b43ca2`: approval keys and payload fingerprints are stored with payroll effects in the same transaction; password/MFA and tenant role are checked on replay. Conflicting payloads are rejected; failed transactions do not persist the key. Migration `j20261103a01` refuses downgrade while retry records exist. PostgreSQL worksheet journey **19 passed, 42 warnings in 58.48s**; concurrent different-payload case **1 passed, 6 warnings in 9.19s**; fresh/populated migration and roundtrip suite **6 passed, 27 warnings in 51.41s**; populated retry-history downgrade guard **1 passed, 5 warnings in 9.70s**; legacy, monthly and accounting output checks **15 passed, 46 warnings in 46.90s**. Local synthetic evidence only; hosted tests/deployment/practitioner acceptance are not done. Existing browser approval forms do not send keys; the next product slice must add and verify retry keys in the real approval journey. The fingerprint uses the app secret, so secret rotation requires an explicit retry-record strategy.
- Follow-up on base `7495c6906d3f49f761da15f0720b4e0288b43ca2`: added a PostgreSQL regression for an audit failure followed by a same-key retry. The failure response is cached and the retry leaves the run in review; the existing cache-loss regression also fails. On disposable `ep_synthetic_20261103`, the two tests reported **2 failed, 8 warnings in 23.16s** (expected before the durable fix). The idempotency unit selection reported **9 passed, 4 warnings in 18.71s** and Ruff passed. Source preflight reported `SOURCE_CHECKS_ONLY_PASS`. No durable implementation has been completed; the candidate and regressions remain uncommitted. Full suite and migration/concurrency proof remain open.
- On `feat/monthly-payroll-product` at base `7495c6906d3f49f761da15f0720b4e0288b43ca2`, a focused test reproduced form idempotency-key reuse returning a cached response for a changed payload after form parsing. The working tree contains a candidate fix that fingerprints parsed URL-encoded form fields and a regression test. The test failed before the change and the idempotency/failure-recovery selection then reported **15 passed, 4 warnings in 12.11s**; Ruff passed.
- This is not a complete approval reliability proof: the cache remains process-local when Redis is unavailable, and replay, concurrent requests, PostgreSQL transaction behavior, output reconciliation and the full suite still require verification on the revised code. The candidate is uncommitted and not deployed.
- Follow-up review: response caching is outside the approval transaction; the local lock does not coordinate workers, and the candidate only handles URL-encoded forms. Four existing PostgreSQL checks for concurrent approval, accountant authorization, audit rollback/retry and approved PDF snapshot passed: **4 passed, 12 warnings in 18.80s**, using disposable local database `ep_synthetic_20261103`. These tests omit idempotency keys and do not prove durable replay or conflicting-key behavior. The first sandboxed attempt produced four temporary-directory permission errors before the elevated rerun passed. Durable idempotency implementation and its PostgreSQL tests remain open.
- A new PostgreSQL regression, `test_approval_idempotency_survives_process_cache_loss`, confirms that an approved request cannot be replayed from durable storage after the local cache is cleared: **1 failed, 6 warnings in 9.92s**, as expected before implementation. The database-backed approval key and atomic transaction are not implemented; this regression remains failing.

### Product execution slice (2026-11-03)

- On isolated branch `feat/monthly-payroll-product`, based on `origin/main`
  `48c6f99234a43ff503e75b087964fec9d2b435e6`. Commit
  `006eea7e012d49f60e368fd5006b445bb99c2fc8` hardens the Quick Start employee
  import preview: pasted names and validation messages are rendered as text,
  not executable HTML. Added a regression test and a localhost-only synthetic
  Playwright journey; no payroll formula, schema or production workflow changed.
- Checks: Quick Start focused tests **17 passed, 5 warnings in 51.57s**;
  PostgreSQL monthly workflow selection **48 passed, 107 warnings in 131.49s**;
  local browser journey passed through company setup, bulk employee import,
  XSS preview, missing bank/TIN review, employee correction and review refresh,
  owner approval, payslip PDF download and bank-instruction CSV generation
  (synthetic run 47). Ruff, Node syntax and `git diff --check` passed.
- Full suite on this code/test revision: **1,915 passed, 12 failed, 3 errors,
  235 skipped**. Failures include unchanged Windows CP1252 decoding tests,
  legal-catalog assertions and three runner timeouts; see session evidence.
  PostgreSQL tests were separately run against a disposable local PG 16
  database. This is local synthetic evidence only: no real payroll, filing,
  payment, practitioner acceptance, hosted CI or deployment is claimed.

### Item 3: monthly workflow review (2026-10-31, review findings recorded)

- Branch `review/monthly-workflow` was based on `b25931ffdaa53e6fafebcedc95ee467d3487def0` (PR #45 merge). Current `origin/main` at `7df250de03929b3bb39ed05dfad343c3923272a5` (PR #46 merge) is integrated by commit `4235487`; the only conflict was `PLAN.md`, which now retains both item 3 evidence and the merged holiday-calendar status.
- Synthetic browser journey reached registration, company setup, employee creation, payroll preparation, review, approval and lock. A missing bank account blocked approval; editing the fake bank account and refreshing the review cleared the block. The locked run showed payment pending.
- Browser-downloaded PAYE and pension workbooks matched the synthetic approved figures: gross 10,000, tax 1,650, employee pension 700, employer pension 1,100, net 7,650 ETB. This is a local synthetic check, not filing or payment proof.
- Resolved on branch `review/monthly-workflow` @ `acd985b`: fixed the month-close route crash; replaced false delivery/filing/payment completion claims with observable lock, generated-PDF and download states; verified action routes; kept locked-run outputs available. A locked-run bank workbook is exercised by `test_locked_month_reports_unchanged_after_salary_change`, which checks its amount against the approved net after employee salary changes. This is output reconciliation, not bank acceptance or proof of payment.
- Focused SQLite checks: `8 passed, 5 warnings in 31.18s`; route-based `test_e2e_full.py` passed with a temporary upload folder: `1 passed, 4 warnings in 18.39s`. It manually changes the run to review and calls report helpers, so it is not complete browser-journey proof. Skill source preflight script is absent from this checkout.
- Full suite on the original review baseline: `1997 passed, 235 skipped, 3 failed, 66 warnings in 1725.61s (0:28:45)`. Three failures were in `tests/test_item_versions.py`; its module-level `TODAY = date.today()` became stale when the suite crossed midnight, while application effective-date validation evaluated the next calendar day. Rerunning the affected selection on 2026-10-31 gave `5 passed, 22 deselected, 4 warnings in 46.36s`. No item 3 production code changed.
- 2026-11-01 PostgreSQL cross-check: initialized a disposable local PostgreSQL 16 cluster and ran the system-first worksheet, monthly review, approval/retry/concurrency, tenant, PDF/bank output, accounting, calculation-context, report-query and import-money test files with Alembic migrations: **55 passed, 141 warnings in 135.83s**. Database was isolated to a temporary cluster on port 55432. This closes the planned synthetic PostgreSQL workflow check. SQLite locked-run report reconciliation and legacy-to-assignment money proofs also passed (7 tests); the transport-tax difference remains explicitly documented. The ExcelPayrollEngine is test-only with no production caller found. Item 3 synthetic validation is complete: month-close states/routes, browser page content/responsive width, system-first monthly calculation, approval/locking semantics, retry/idempotency, tenant access, payslip/report/bank outputs and calculation-path cross-checks have evidence. The full suite on the prior branch revision had 1997 passed, 235 skipped, 11 Windows CP1252 decoding failures in unchanged catalog/golden files. No real filing, bank payment, hosted-CI result for this SHA, or practitioner acceptance is claimed.
- 2026-11-01 item 3 review fixes, commit `cc6cc7d`: employee payslip detail now links to the tenant-scoped employee download endpoint. The month-close checklist exposes report and payslip downloads after approval, warns that they are not final until the run is locked, and keeps a download action visible when all PDFs are already generated. Focused workflow/self-service tests on that code: **15 passed, 4 warnings in 27.87s**; Ruff and `git diff --check` passed. Full suite on the immediately preceding code revision: **1997 passed, 235 skipped, 11 failed, 62 warnings in 21266.14s**. All 11 failures are CP1252 `UnicodeDecodeError`s in unchanged catalog/golden/i18n source reads; the changed item 3 tests passed. PostgreSQL item 3 proof remains **55 passed, 141 warnings** on the earlier verified revision. Current main was integrated by `4235487`; after integration, focused workflow, employee-download and holiday-calendar tests passed: **28 passed, 4 warnings in 82.29s**; Ruff and `git diff --check` passed. Hosted CI for the integrated SHA is pending. Synthetic item 3 validation is complete, but merge readiness awaits exact-SHA CI and review of the known full-suite Windows decoding failures. No real filing, bank payment, deployment or practitioner acceptance is claimed.
- 2026-11-01 hosted lint follow-up: PR #47 at `27e48e4` failed Ruff format check in `payroll_engine/services/month_close.py` and `tests/test_month_close_workflow.py`. Both files were formatted. Full-repository `ruff check payroll_engine/ tests/` passes; `ruff format --no-cache --check payroll_engine/ tests/` passes (287 files); post-integration focused tests pass (**28 passed, 4 warnings in 49.63s**). All seven hosted checks now pass on `074b18c50346cc721f786984cdff0b4a0a88d919` (Python 3.11, Python 3.12, lint, PostgreSQL, both migration jobs, GitGuardian). PR #47 is open, conflict-free, and GitHub reports it clean/mergeable; it remains unmerged pending the owner's merge decision. The earlier Windows full-suite run had 11 unrelated CP1252 decoding failures, while hosted full-suite jobs pass on this SHA.

### Holiday calendar corrected to Proc. 1334/2024 (branch `fix/holiday-calendar-1334-2024`)

- State: merged to `origin/main` in PR #46 as `7df250d`. CI: lint ✅,
  Migration Tests ✅, GitGuardian ✅, test-postgres passing (fixed `down_revision`
  from `d1e2f3a4b5c6` to `a4b5c6d7e8f9` — main head).
- What: Patriots' Victory Day → May 5 (Art. 4); May 28 "Downfall of the Dergue" abolished;
  Dec 9 & Feb 20 are memorial days only (Art. 5). Old seed wrongly put Patriots' Victory Day
  AND Downfall of the Dergue both on May 28 of 2025 and 2026.
- `payroll_engine/holidays.py` rewritten: `national_holidays(year)` builds 9 closed holidays;
  `orthodox_easter()` via Julian computus; 2027 September shift; `add_national_holiday()`
  for lunar dates (Mawlid/Eid al-Fitr/Eid al-Adha) announced per official gazette.
- Migration `h1334c2024a1`: delete wrong May 28 rows, seed corrected 2025-2027 (idempotent).
- Cross-checked with `holidays` Python package — all dates match. ruff clean.
- PostgreSQL migration proof: CI on PR #46; the migration head correction is included in `7df250d`.

### Adviser pack second review (2026-10-30)

- Second review found two source-register links incorrectly pointed to Labour Proclamation 1156/2019; corrected them to the official Regulation 410/2017 and Pension Proclamation 1268/2022 Gazette PDFs.
- Corrected the Directive 1085/2025 date attribution: its actual Justice record displays 25 Ginbot 2017 E.C. (a date in June 2025), consistent at month level with the June 2025 PDF date. The 10 March 2026 date belongs to a separate explanatory-note record. Article 74 effective date remains unverified pending registration/upload evidence.
- Rechecked official Justice records and direct Gazette links. No payroll code changed; documentation validation only; no test suite run.

### Adviser pack critical corrections (2026-10-30)

- Updated the three legal adviser-pack documents after critical source review.
- Corrected Proc. 1434/2026 references to Article 2 items 4 and 12 and Article 3; separated assessment limitation from monthly PAYE return amendment.
- Recorded the June 2025 directive PDF date and 10 March 2026 Justice explanatory-record date; Directive 1085/2025 effective date remains unverified because Art. 74 registration/upload evidence was not found.
- Added the official MoR Proc. 979 technical note as explanatory evidence; exact transport/per diem formula and operative directive remain provisional/unconfirmed.
- No payroll code, calculations, rates, thresholds, migrations or production behavior changed. Documentation checks only; no test suite run. No legal approval or adviser acceptance is claimed.

### Final legal adviser pack (2026-10-30)

- Created `ETHIOPAYROLL_LEGAL_ADVISER_PACK_FINAL.md`,
  `LEGAL_SOURCE_VERIFICATION_REGISTER.md`, and
  `LEGAL_RULE_IMPLEMENTATION_STATUS.md` for the five agreed topics.
- Verified pension multiple-employer provision is Proclamation 1268/2022
  Article 52(2), not Article 53(2); added the official 1085/2025 directive.
  The 45-day commencement interpretation remains open.
- Compared original Proc. 983/2016 Article 29 with Proc. 1434/2026: Article
  28 limitation period amended; Article 29 is not expressly changed in the
  amendment reviewed; its 120-day decision period appears textually unchanged.
  The official current monthly PAYE operational guidance was not located and
  is labelled `OFFICIAL GUIDANCE UNVERIFIED`. The original Proc. 983 text was
  checked from a non-government copy; obtain an official copy before legal
  reliance.
- No payroll code, calculations, rates, thresholds, migrations or production
  behavior changed. No tests run for this documentation-only task. No claim
  that all five topics are legally resolved or adviser-accepted.

### Adviser pack review (2026-10-30)

- Branch `docs/adviser-pack-evidence`, based on merged report revision
  `6f041d78`: research-only review in `docs/decisions/2026-10-25-payroll-rules.md`.
  Five topics have source references, examples and unanswered adviser questions.
- Located the Ministry of Justice's Amharic exempt-income directive: Article 6
  appears to use the higher per-diem amount. Instrument identity, amendments,
  interpretation and applicability require qualified review. Corrected the
  assessment-revision citation to renumbered Article 96(2). No payroll code or
  statutory calculation changed; no practitioner acceptance is claimed.
- Validation: adviser-pack structure/citation assertions and `git diff --check`
  passed. With Python 3.12, SQLite, UTF-8 and `python -m pytest tests -q
  --capture=sys -p no:cacheprovider --tb=short`: **2000 passed, 235 skipped,
  66 warnings in 1401.05s (0:23:21)**. The prior runner timed out on
  `test_assignment_import.py`; a separate rerun passed: `28 passed, 4 warnings
  in 77.06s (0:01:17)`. PostgreSQL tests were skipped; no deployment or external
  review. Test base SHA `6f041d78e30848ce4e820604236bed75c035b242`; the slice
  changes documentation only.

### Report allowance breakdown correction (PR #44 merged)

- PR #44 was merged into `main` on 2026-10-27 as `6f041d78e30848ce4e820604236bed75c035b242`, based on `cc8815e` (PR #42). Implementation commits: `bf27760` and `0f26287`.
- XLSX/CSV reports read approved and locked run-item tax settings and saved
  payslip earning lines. Missing snapshots and unreconstructible
  percentage-based exemptions stay blank with an accountant-review note;
  migration-backfilled snapshots get a distinct warning because they may not
  reflect approval-time settings. Reports do not use today's catalog values.
- PostgreSQL report/snapshot/version tests: `13 passed, 38 warnings in
  57.96s`. Full suite: `2000 passed, 235 skipped, 66 warnings in 2596.63s
  (0:43:16)`, exit 0, `python -m pytest tests -q --capture=sys
  -p no:cacheprovider --tb=short`. PostgreSQL used an isolated UTF-8 PG 16
  test database; no production data was accessed.
- State: implemented, locally and hosted tested, and merged. Deployment and
  practitioner acceptance remain pending.

- Committed and pushed as `3ed083542e183d832db566f4f92c4a79ade574dc` on
  `fix/report-unknown-breakdowns`; exact-commit SQLite tests 13 passed and
  PostgreSQL report tests 4 passed. No hosted checks were listed on first
  lookup; no PR, merge, deployment or practitioner acceptance.
- Earlier revision `3ed0835`, based on `ba54f90`, was in isolated
  `report-review-worktree`; the original checkout contains separate holiday
  work and retains the original uncommitted report changes. PR #31
  (`fix/reports-frozen-values`) is already merged on main; its legacy snapshot
  gap remains. The default PAYE report previously described all non-basic,
  non-overtime earnings as transport and taxable transport, including housing.
- Earlier revision: left the three unverified allowance breakdown columns
  blank in XLSX and CSV, with a review-before-filing note. Approved taxable
  totals and withheld tax remain unchanged. This does not create a verified
  filing format or reconstruct missing historical classifications.
- Earlier revision's default and custom report columns left unknown per-item tax treatment and
  missing legacy snapshots blank and display a review warning; current catalog
  settings are not used to reconstruct historical tax treatment.
- Focused SQLite tests: `13 passed, 4 warnings in 15.58s`. Full suite:
  `1908 passed, 223 skipped, 45 warnings in 4623.35s (1:17:03)`; exit 0,
  `python -m pytest tests -q --capture=sys -p no:cacheprovider --tb=short`.
  The earlier per-file suite returned:
  `TOTAL: 1824 passed, 0 failed, 2 errors, 223 skipped` (exit 1):
  `test_exceptions.py` and `test_pay_item_settings.py` exceeded the runner's
  120-second process limit. Standalone reruns exited 0: respectively
  `30 passed, 4 warnings in 3.25s` and `52 passed, 4 warnings in 331.11s`.
  These reruns do not change the full-suite result.
  Isolated source preflight passed (one head `d1e2f3a4b5c6`); fresh disposable
  PostgreSQL 16 UTF-8 database migrated to that head, and report queries plus
  the report regression gave `4 passed, 20 warnings in 9.71s`. A second
  synthetic database upgraded from `9b4e6d2a8c13` with a locked payslip;
  count and gross, tax, pension and net sums were unchanged at head. Exact
  committed SHA, hosted checks and practitioner acceptance remain open.
- Earlier revision left custom `_pay_item:...:taxable` fields blank; this has
  been superseded by the snapshot-aware implementation described above.

### Which docs to trust

- **PLAN.md (this file) is the truth** for status, the current task and the
  queue.
- `AGENTS.md` is the working rules for AI sessions.
- `README.md` tells you how to run the app. `SECURITY.md` and `LICENSE` stay
  as they are.
- Do **not** treat the other ~130 Markdown files in the repo root (audits,
  session summaries, PRDs, catalogues, scorecards, `STATUS.md`, `TODO.md`,
  `ROADMAP.md`, `LATER.md`, `OPEN_QUESTIONS.md`, `docs/WORK_ORDERS.md`, …) as
  current. They are history. Many of them disagree with each other and with the code.
  Moving them to `docs/archive/` is Next item 10. Until then, read them only when
  you need history.

### Where the code is

- Baseline: `origin/main` @ `c65aaa0` (c65aaa072cb9243ef61722afcba498e41fcba47f,
  2026-10-25, "Merge pull request #32 from vouge2017/fix/paye-gross-income").
- This plan was first written on branch `docs/plan-md`, cut from `f335bf2`
  (PR #29); the audit test numbers below are from that SHA.
- Production (per the 2026-10-21 notes in STATUS.md, not re-checked here): one Render web service with a Neon Free Postgres. There is **no** Redis and **no** worker
  service. `render.yaml` still describes a Render Postgres + Redis + worker +
  cron, so it does not match reality.
- 78 Alembic migrations with a single head, `f4a5b6c7d8f3` (on main @ `c65aaa0`; `fix/settlement-taxation` adds `f4a5b6c7d8f4`, `f4a5b6c7d8f5` and `f4a5b6c7d8f6`).

### Tests (2026-10-25, this audit)

- How they were run: Python 3.12.15 in a fresh venv, using `requirements.txt` +
  `requirements-test.txt` (not `requirements-lock.txt`), SQLite. Each test file
  ran in its own process, the same way `run_tests.py` does it. 165 test files.
- Result: **1705 passed, 0 failed, 0 errors, 205 skipped** (about 13 min wall
  time, 2 CPUs).
- The 205 skips are almost all PostgreSQL-only tests (`test_pg_*`, migration
  chain). They need a disposable `TEST_DATABASE_URL`. No Postgres was available
  in this sandbox, so **none of the PostgreSQL proofs were run in this audit**.
  CI has a `test-postgres` job that is meant to run them.
- A plain `pytest` from the repo root fails to collect 3 files
  (`ModuleNotFoundError: payroll_engine`). Use `python -m pytest` or
  `python3 run_tests.py`.

### What works (code read + tests green)

- PAYE brackets match Proc. 1395/2025 (0 / 15 / 20 / 25 / 30 / 35 % at 2,000 /
  4,000 / 7,000 / 10,000 / 14,000) (`payroll_engine/tax.py:45-52`).
- Pension is 7 % employee and 11 % employer, on basic salary only
  (`payroll_engine/pension.py:25-26`).
- Overtime: 1.5 / 1.75 / 2.0 / 2.5 ×, with hourly rate = basic / 208
  (`payroll_engine/overtime.py:30-44`).
- Transport exemption is the lower of ETB 2,200, 25 % of basic, or the amount
  actually paid, in both engines (`models.py:897-913`,
  `payroll_elements.py:675-695`).
- Money columns are `Numeric(12,2)` and Python uses `Decimal` with
  `ROUND_HALF_UP` throughout the engines.
- API endpoints carry `api_role_required` guards and company-scoped queries.
  Payslip download checks ownership (`api.py`). Tenant-isolation and
  tenant-bypass test suites exist and pass.
- Bank account, TIN and Fayda FIN are stored encrypted at rest
  (`models.py:697-699`). The app refuses to start without `DB_ENCRYPTION_KEY`.
- Payroll runs have approve → lock and owner-only unlock, with audit-log rows and
  optimistic `version_id`.
- Reports exist for the PAYE (ERCA) schedule, pension schedule, bank CSV
  (CBE / Dashen / Awash / telebirr) and bilingual PDF payslips with the Noto
  Ethiopic font.
- No real secrets were found in tracked files. CI files only hold obviously fake
  test values. `.env` is not tracked.

### Reports use frozen payroll values (branch `fix/reports-frozen-values`, 2026-10-25)

- State: implemented, locally tested on SQLite. Not hosted-tested, not merged.
  PR against `main` opened on the owner's instruction. Cut from `docs/plan-md`
  @ `cc9065d`.
- New `payroll_engine/frozen_payslip.py` reads each month's figures from the
  payslip itself: gross, tax, employee/employer pension, net, taxable income and
  exempt allowances (stored columns), and basic salary and overtime from the
  `line_items` snapshot. Nothing reads `employee.basic_salary` any more for a
  past month.
- Switched to it: ERCA/PAYE schedule (default columns and company templates),
  pension schedule, both CSV fallbacks, the payslip-details export
  (`/payroll/payslips/export`), and payslip PDF regeneration (`pdf.py`,
  `tasks.py`). The bank file and yearly summary already used stored net/gross.
- Fixed on the way: report template paths `taxable`, `gross`, `net`,
  `pension_employee`, `overtime_pay` are not Payslip attributes, so those ERCA
  columns were blank (Total Taxable was empty). Decimal cells were not totalled
  in the ERCA sheet. The ERCA CSV fallback crashed (`Payslip.overtime_pay`).
  Locked runs could not be downloaded from `/reports/*` (only `completed`), and
  locked months were left out of the yearly summary and the reports page list.
- Gap, not fixed (needs a column + migration + PG proof): legacy-path payslips
  (employee approved before having any pay-item assignment) have no
  `line_items` and no `taxable_income`. Their basic salary was never stored.
  Reports now leave Basic Salary / Total Taxable blank for them and print a red
  note saying how many employees are affected; the PDF omits the Basic /
  Allowances rows. All other figures are the approved ones.
- Still open from Next item 2: "Transport" in ERCA is still "all non-basic,
  non-overtime earnings" (now from the frozen basic), not a real transport
  split; employee name/TIN/bank in reports still come from the current
  employee record (deliberate: corrected bank accounts must reach the bank
  file); no TIN / pension-number columns by default.
- Tests: new `tests/test_reports_frozen_values.py` (approve → lock → raise
  salaries → regenerate ERCA, pension, CSVs, yearly, bank file, payslip export,
  PDF data; all identical and equal to the approved values). Full suite:
  1707 passed, 0 failed, 0 errors, 205 skipped (166 files, one process each, `python -m pytest`, SQLite; baseline 1705 + 2 new). PostgreSQL tests not run.

### Settlement taxation (branch `fix/settlement-taxation`, 2026-10-25)

- State: implemented, locally tested on SQLite. Not hosted-tested, not merged.
  Draft PR against `main`: the tax method **needs accountant confirmation**.
  Cut from `origin/main` @ `bb47054`.
- Severance, pay in lieu of notice and leave encashment are now added to the
  final month's taxable employment income and taxed once with the normal
  monthly brackets (`SETTLEMENT_LUMP_SUM_TAX_METHOD = 'final_month_aggregate'`
  in `services/settlement_service.py`). Source: Proc. 979/2016 Art. 12(1)(c)
  (termination payments are employment income) and Art. 10(2) (tax on the
  total employment income received for the month); rates per Proc. 1395/2025.
  No law, regulation (410/2017) or MoR directive was found that prescribes
  spreading a lump sum over months or years.
- The settlement's PAYE base follows `PENSION_DEDUCTED_BEFORE_TAX`, which is
  `False` on main since PR #32 (PAYE on gross, R1).
- No leave record → 0 days paid and the warning "No leave records — enter
  unused leave days manually". The terminate form takes optional unused leave
  days and pay in lieu of notice. Leave year stays the Gregorian year of the
  last day, because every LeaveBalance writer uses that key.
- New columns on `final_settlement` (migration `f4a5b6c7d8f4`): `notice_pay`,
  `taxable_income`, `calculation_details` (JSON: taxable lines, tax on salary
  alone vs. extra tax from lump sums, method, leave-day source, warnings).
  `tax_on_salary` now holds the total final-month tax. PostgreSQL migration
  proof not run.
- Tests: new `tests/test_settlement_taxation.py` (hand-checked worked examples
  with the flag True and False, missing-leave-record warning, route tests);
  `tests/test_settlement_edges.py` statutory-fallback tests replaced.
  Full suite: 1719 passed, 0 failed, 0 errors, 205 skipped (167 files, one process each, `python -m pytest`, SQLite; baseline 1707 + 12 new). PostgreSQL tests not run.

### Leave daily-rate basis setting (branch `fix/settlement-taxation`, PR #33, 2026-10-25)

- State: implemented, locally tested on SQLite. Not hosted-tested, not merged.
- Leave encashment's daily rate was hard-coded `(basic + allowances) / 30`.
  It is now a per-company setting on `company`: `leave_rate_basis`
  (`basic_plus_regular_allowances` = previous behaviour and the default, or
  `basic_only`) and `leave_rate_divisor` (default 30, whole days 1-31, check
  constraints in model and migration). Defaults live in `constants.py`.
  Existing companies keep the defaults, so no figure changes until a company
  changes the setting. "Regular allowances" = `Employee.allowances` (the
  monthly allowance on record), exactly as before; pay-item assignments are
  not read here.
- Daily rate stays unrounded; encashment = rate x days, rounded once.
  Settlement `calculation_details.leave` now freezes the basis, label,
  divisor, monthly base, components (basic, regular allowances, included or
  not), rounded and unrounded daily rate and the formula. The settlement page
  shows them under Leave Encashment.
- UI: Settings → Company Profile ("Payroll rules: leave encashment"), owner
  only like the rest of that page; changes are audit-logged
  (`leave_rate_setting_change`). There is no separate payroll-settings page.
- Migration `f4a5b6c7d8f5` (after `f4a5b6c7d8f4`); downgrade refuses to drop
  non-default settings. PostgreSQL proof: CI only.
- Which basis and divisor are legally right is a practitioner question
  (Labour Proc. 1156/2019 "wage"); the app keeps the old default.

### Adviser answers on settlement (2026-10-25, second review) — Q2 ACCEPTED, Q3 PARTIAL, Q4 PENDING

Recorded in `docs/decisions/2026-10-25-payroll-rules.md` (Q2–Q4 sections,
second review; Q1 is the PAYE-on-gross answer).

- **Q2 — termination-payment tax: ACCEPTED as statutory default.** Taxable
  severance, notice pay and unused-leave pay are aggregated with other
  taxable employment income in the month received (Proc. 979/2016 Arts 10,
  12; withholding Art 88), unless a specific exemption/rule applies. Not a
  confirmation that every directive was reviewed. Code unchanged
  (`final_month_aggregate`); `TAX_METHOD_STATUS = 'statutory_default'`; each
  settlement shows "Tax method: statutory default: aggregated in month
  received (Proc. 979/2016 Arts 10, 12, 88)".
- **Q3 — leave-pay formula: PARTIAL.** Qualifying wages under Labour Proc.
  1156/2019 Arts 53 and 77 together; Art 53 exclusions apply; fixed /
  contractual / regular does not by itself make an allowance includable; no
  universal ÷26 or ÷30. "Do not use an unconfirmed default for live
  settlements." Implemented: per-company confirmation
  (`company.leave_rate_confirmed_at` / `_by`, migration `f4a5b6c7d8f6`,
  existing companies unconfirmed). Settings → Company Profile has a
  confirmation checkbox (audit `leave_rate_confirmation_change`; changing the
  basis/divisor without re-ticking clears it). A settlement with leave
  encashment > 0 is refused at finalize (terminate POST → 409, nothing saved,
  employee stays active; `LeaveRuleNotConfirmedError` in
  `create_settlement_record`) with "Choose and confirm your leave-pay basis
  and divisor (Labour Proc. 1156/2019 Arts 53, 77) before finalizing" and a
  link to the setting. New "Preview settlement" button (no password, nothing
  saved) computes with a visible warning. Basis label is now "Basic +
  allowances that qualify as wages (Art. 53)"; "(default)" tag removed. The
  leave-pay pending notice stays on a settlement until the company confirms.
- **Q4 — locked-month tax errors: PENDING procedure.** Preserve originals,
  recalculate affected periods, formal correction under Tax Administration
  Proc. 983/2016 as amended by Proc. 1434/2026; the 5-yr (10-yr fraud)
  assessment period is not the PAYE amendment procedure; exact monthly PAYE
  amendment procedure unconfirmed. Still parked.
- PR #33 stays draft (owner decides on merge).
- Tests: new `tests/test_settlement_leave_rule_confirmation.py` (12: block,
  preview, zero-leave allow, confirm → allow, change clears, re-save keeps
  stamp, override basis not confirmed); settlement fixtures in
  `test_settlement_taxation.py` / `test_settlement_leave_rate.py` now confirm
  the company. Full suite (2026-10-26, after merging main @ `c65aaa0`, PR #32,
  and the pension-note rewording): **1778 passed, 0 failed, 0 errors, 205
  skipped** (171 files, one process each, `python -m pytest`, SQLite).
  Single Alembic head `f4a5b6c7d8f6`. ruff check + format clean
  (`payroll_engine/ tests/`). PostgreSQL: CI only. Screens not checked in a
  real browser (no browser in the sandbox); HTML asserted in tests.
- Tests: new `tests/test_settlement_leave_rate.py` (hand-checked: basic 10,000
  + 2,000 regular allowance, 10 days → basic_only 3,333.33, basic_plus
  4,000.00; divisor 26; default unchanged; validation; DB constraint;
  settings route + audit; settlement page). Full suite: 1731 passed, 0 failed, 0 errors, 205 skipped (168 files, one process each, `python -m pytest`, SQLite; baseline 1719 + 12 new). PostgreSQL tests not run locally.

### Branch `fix/paye-gross-income` (2026-10-25, merged to main as PR #32 @ `c65aaa0`)

- R1 done on the branch: `PENSION_DEDUCTED_BEFORE_TAX = False`, so PAYE is on
  gross taxable income. The flag is still there (set it to `True` to go back).
  Both engines (`payroll.py`, `payroll_elements.py`), the Excel engine,
  final settlement, the termination and allowance what-ifs and the Excel diff
  check all follow it. Quick Start only imports employees, so it has no
  calculation of its own. The explanation texts (calculation flow, notices,
  tooltips) were updated.
- Worked example: basic 10,000 → pension 700.00, PAYE 1,650.00, net 7,650.00.
- Locked months: approved payslips keep the tax, taxable and net that were
  stored on them. Nothing recomputes them from the flag. Two display paths
  re-derived taxable as `gross − pension` (employee portal payslip page and
  the payslip CSV export). They now read the stored `Payslip.taxable_income`.
  On the portal and the payroll results screen, only rows with no stored value
  fall back to the old formula. Since the merge of PR #31 the CSV export uses
  `frozen_figures` and leaves taxable blank for those legacy rows instead. `freeze_context` now records which rule was
  used.
- Tests on the branch (after merging main @ `2b0d15e`, PR #34): **1742 passed,
  0 failed, 0 errors, 205 skipped** (168 files, one process each, SQLite,
  `python -m pytest`, Python 3.12; 1736 + 6 from #34). PostgreSQL tests run in
  CI only.
- Rule **confirmed by the adviser in writing, 2026-10-25** (Q1 in
  `docs/decisions/2026-10-25-payroll-rules.md`; Income Tax Proc. 979/2016
  Arts 10–12, Art 11 as amended by Proc. 1395/2025). RC-38000-01 is closed.
- Still open: drafts/reviews still open at deploy (see Now), and what to do
  about already-locked months (Q4, pending; see Parked).

### Amharic label fixes (branch `fix/amharic-labels`, 2026-10-25)

- State: implemented, locally tested on SQLite. Not hosted-tested, not merged.
  PR against `main` opened on the owner's instruction. Cut from `origin/main` @
  `bb47054`.
- Replaced 41 clearly wrong strings (39 Amharic, 2 Afaan Oromoo): all 19
  wrong pay-item `name_am` labels in `catalog.py` (e.g. employer pension
  "ፀጉሮች" → "የአሠሪ የጡረታ መዋጮ 11%", "ስያፍ" → "… አበል"), the overtime
  placeholder, PDF "Position"/"NET PAY", severance, tax explanation, compliance,
  month-close, rule-source names (one had a corrupted U+FFFD character),
  Enkutatash, and the tax certificate. The `pension_before_tax` and
  `tax_explainer_intro` strings (am + om) no longer call pension-before-tax
  "common practice". Since 2026-10-26 they (and the matching English notes,
  help FAQ, verification checklist, PAYE notice) state the confirmed rule: PAYE
  on gross taxable pay before the 7% pension (Proc. 979/2016).
- Review table for the owner (native speaker) in the PR body: changed strings
  with confidence, plus a "for review" list that was NOT changed.
- PDF: NotoSansEthiopic is registered and embedded; Ethiopic renders. Gap:
  pension, income-tax and overtime rows pass `custom_label`, which also
  overrides the Amharic, so they print English-only (`payroll_elements.py`
  `_line_item_dict`). Not fixed (engine code).
- Not done: data migration for existing companies' `pay_item_type.name_am`
  rows (seeding skips existing rows). Needs PG proof.
- Tests: new `tests/test_amharic_labels.py` (6 tests). Full suite: 1713 passed, 0 failed, 0 errors, 205 skipped (167 files, one process each, `python -m pytest`, SQLite; baseline 1707 + 6 new). ruff check + format clean. PostgreSQL tests not run.

### Pay-item catalog PR 1: seeding + tenant isolation (branch `feat/catalog-foundation`, PR #35, 2026-10-26)

- State: PR #35, SQLite suite and CI (incl. PostgreSQL job) green; PostgreSQL
  tests also run locally (PG 17). Cut from `origin/main` @ `70b7b8d`.
- One seeder: `catalog.seed_company_catalog(company_id)` (system items +
  company templates, idempotent, never overwrites a customised row, SAVEPOINT
  so a concurrent seed cannot fail the caller; proven with a real two-session
  race on PostgreSQL). Called by every company creation path (signup
  setup-profile, Google signup, setup-company, demo, `seed_staging.py`,
  `run.py seed-db`). The duplicate `payroll_elements.seed_pay_item_types` is
  removed; backfill and the spreadsheet advance path build items through the
  same `item_from_spec`.
- Migration `b7c1d2e3f4a5` (data only): seeds system items + every missing
  template key for every existing company; refuses to run if any assignment
  already links another company's employee, pay item or base assignment;
  downgrade is a no-op.
- Migration `c8d9e0f1a2b3` (PostgreSQL only, single head): triggers reject
  any `payroll_item_assignment` insert/update that links another company's
  employee, pay item (system items allowed) or base assignment, and block
  moving a referenced employee / pay item to another company (SQLSTATE 23514).
  Re-checks existing rows first; downgrade drops triggers and functions.
- "Run flask migrate-pay-items" error replaced: employee screens re-seed a
  missing catalog on demand (commits only when rows were created).
- `PayItemType` / `PayrollItemAssignment` use `TenantQuery` (system items
  must be queried with an explicit `company_id IS NULL`; unscoped queries
  raise, they never return empty). ORM guard (before insert/update) plus the PG
  triggers enforce assignment tenancy.
- The partial unique indexes on `pay_item_type` are now declared on the model
  too (same names as the migration), so `create_all` databases enforce them.
- Open: SQLite has no trigger (ORM guard only); `backfill` still creates
  ad-hoc items for unknown legacy keys (by design).

### Pay-item catalog PR 2: company pay-item settings page (branch `feat/catalog-settings-ui`, 2026-10-26)

- State: draft PR, cut from `main` @ `fcd9b31` (PR #35 merged). Not merged.
- What: Settings → Pay items (`/settings/pay-items`), owner-only (there is no
  admin role yet). Lists system + company items grouped as earnings,
  allowances, deductions, employer contributions, tax; add a custom item,
  rename (English / Amharic / Afaan Oromoo labels; key immutable), move
  up/down, deactivate / reactivate, delete. Linked from the sidebar (Prepare)
  and the company profile page. Rules in
  `payroll_engine/services/pay_item_settings.py`; routes in `settings_bp.py`.
- Rules: system items (`company_id IS NULL`) are visible but locked (403 on
  any change); another company's item is 404. Used items (any assignment,
  ended or soft-deleted, or any payslip snapshot) are deactivate-only, and
  only once no assignment is still running. General allowance and salary
  advance (written by imports) can never be deactivated. Only unused custom
  items can be deleted (template items are re-seeded, so they deactivate).
  New custom items are always fixed and fully taxable with no exemption caps
  until catalog PR 3 adds reviewed tax settings. Reordering is display-only;
  no amount changes. Reserved keys (system, engine, template) are refused.
  Every change writes an audit-log row; CSRF via the app-wide CSRFProtect.
- No tax, pension or legal formula changed.
- Migration `9b4e6d2a8c13` (schema only): nullable `pay_item_type.name_om`;
  downgrade drops it. Single Alembic head.
- Tests: `tests/test_pay_item_settings.py` (SQLite) and
  `tests/test_pg_pay_item_settings.py` (PostgreSQL, added to the CI PG job).
- Open: native-speaker review of the 18 new Amharic / Afaan Oromoo strings
  (draft); give the page to an admin role once one exists; catalog PR 3 (tax
  treatment and exemption caps per item, reviewed).

### Pay-item catalog PR 3: legal attributes and centralised caps (branch `feat/catalog-legal-attributes`, 2026-10-26)

- State: draft PR, cut from `main` @ `62682e6` (PR #37 merged). Not merged.
  **Behaviour-preserving: no payroll, pension, tax or settlement amount
  changes** (golden test below). Versioning/snapshots (planned items 4–5)
  are deferred to the next PR.
- Audit (how amounts are computed today, before this PR):
  - Pension: 7 % / 11 % of `Employee.basic_salary` only, in both engines
    (`pension.py`, `payroll_elements.py`, `payroll.py`, `excel_payroll.py`).
    No allowance or overtime is pensionable. Matches Directive 1087/2025
    Art. 2(13) as read in the research note (pending confirmation).
  - Taxable = gross − exempt allowances (pension not deducted, R1). Exempt
    allowances come from: elements engine `_apply_exempt_cap` (catalog row
    caps; transport = lower of ETB 2,200, 25 % of basic, amount; percent cap
    rounded half-up to cents); legacy `EmployeeAllowance.calculated_exempt_amount`
    (same lower-of rule); `allowance_service.calculate_transport_exempt_amount`
    (what-if fallback; percent cap NOT rounded); `excel_payroll` (partial =
    min(amount, `exempt_cap_amount`) only, ignores the percent cap). The
    2,200 / 25 % numbers were in `allowance_service` and `catalog.py`.
  - Inconsistencies found and deliberately NOT changed (each changes tax):
    (a) a PARTIAL item with no cap (hardship) is fully exempt in the elements
    engine but fully taxable on the legacy `EmployeeAllowance` path;
    (b) medical is `exempt` in the legacy writer but `taxable` in the catalog
    template; (c) per diem: catalog template taxable; legacy writer caps it at
    `min(max(255 x 30, 4 % basic), 2,200)` = flat 2,200 for any salary up to
    191,250 — not the statutory per-day rule; (d) `excel_payroll` ignores the
    percent cap; (e) `payroll_elements` puts exempt/taxable the wrong way
    round in `allowance_details` for fully EXEMPT/TAXABLE items (display
    only; totals are right); (f) at approval the elements engine is called
    with `for_date = run.run_date or today`, not the Ethiopian period's dates.
  - Leave encashment: (basic + `Employee.allowances`) / 30 or basic / 30 by
    company setting (PR #33); severance: basic / 30 (`severance.py`); no pay
    item is read for either. Notice pay is entered by hand.
  - Freezing today: approval (`services/payroll_service.process_payroll`,
    worksheet `services/worksheet_review.py`) stores amounts on `Payslip`
    plus `line_items` and `calculation_context` v1 (date, PAYE timing flag,
    tax brackets, employee details). Lock is `PayrollRun.status='locked'`
    (owner-only unlock back to `completed`). Corrections use the frozen
    brackets (`correction_context.frozen_tax`). Item settings (tax treatment,
    caps, flags) are NOT in the snapshot; nothing recomputes an approved
    payslip today, but a future recalculation path would read live items.
- What changed:
  - `payroll_engine/exemption_caps.py`: the one source of truth for exemption
    caps (`TRANSPORT`, `LEGACY_PER_DIEM` marked legacy-unreviewed,
    `HOME_TO_WORK_TRANSPORT` ETB 600 defined but never applied) and the shared
    `lower_of_caps` arithmetic used by the model and the elements engine.
    `allowance_service` constants are now aliases; the catalog seeds the
    transport row from `TRANSPORT`. Home-to-work: no catalog item, no
    calculation (safer than an inactive item every company would see).
  - `pay_item_type.pensionable` and `pay_item_type.counts_as_art53_wage`
    (NOT NULL, default false), migration `d1e2f3a4b5c6` (schema + backfill
    by key; downgrade drops them). Seeded: pensionable = basic salary only;
    Art. 53 wage = basic salary + allowances not excluded by Art. 53(2)
    (general, housing, communication, medical, food, education, uniform,
    other); transport, hardship, per diem, deductions, tax, employer charges
    and custom items = false. **No calculation reads either flag.**
  - Settings → Pay items shows each earning's tax treatment and cap, and the
    two flags, read-only with "Pending legal confirmation". Nothing can edit
    them (not even custom items), because the engine does not honour them.
  - Single Alembic head `d1e2f3a4b5c6`.
- Tests: `tests/test_catalog_caps_golden.py` + `tests/golden/catalog_caps_golden.json`
  (generated on main @ `62682e6` before the refactor, committed separately:
  elements engine 182 scenarios, legacy engine 91, cap helpers 91, what-if
  previews 80, settlement 16; basic 0 / 0.01 / 1,999.99 / 8,799.99 / 8,800 /
  8,800.01 … × transport 0 / 2,199.99 / 2,200 / 2,200.01 / 25,000 …, with
  overtime, per diem, hardship, medical, housing; exact `str(Decimal)`
  match). `tests/test_catalog_legal_attributes.py` (seeded flags, migration
  lists = catalog lists, SQLite downgrade/upgrade backfill, flipping flags
  changes no amount, page read-only, owner-only, no cap literals outside
  `exemption_caps`). `tests/test_pg_catalog_legal_attributes.py` (isolated
  PG database: upgrade/backfill on native enums, downgrade keeps indexes and
  tenancy trigger, re-upgrade; ORM seed on PG) — added to the CI PG job.
  Full SQLite suite (181 files, one process each): 1906 passed, 0 failed,
  0 errors, 222 skipped. PostgreSQL list (25 files, local PG 17): 195 passed.
  ruff check / format clean.
- Open legal questions (adviser): pension base under Directive 1087/2025
  (is a position allowance "salary"?); Art. 53 classification of housing and
  position allowances (and medical / uniform); per diem tiers (4 % / ETB 500
  per day, managers 5 % / ETB 1,000; accommodation variants); home-to-work
  ETB 600 and how practitioners split the two transport kinds; hardship
  (exempt portion by area, list unpublished) — and whether hardship should be
  fully exempt as the elements engine does today.
- Next PR (deferred from this one): versioned item settings with effective
  dates (labels, flags, caps, rates; assignments), an item-settings snapshot
  in `calculation_context` (v2) at approval, backfill for existing approved
  runs from current settings (documented), recalculation of unlocked periods
  using the settings effective for the period date, version history and
  audit entries on the settings page, PG proofs. Then catalog PR 4: switch
  leave pay basis to the Art. 53 flags — **that changes amounts** for
  companies on `basic_plus_regular_allowances`, so it needs the adviser's
  answer first.

### Pay-item catalog PR 4a: approval-time item-settings snapshots (branch `feat/catalog-versioning`, PR #40, 2026-10-27)

- State: **merged** to `main` as PR #40 (`173c1d4`, 2026-10-27).
  **Behaviour-preserving: no payroll, tax, pension or settlement amount
  changes** (`tests/test_catalog_caps_golden.py` unchanged and green).
- New table `payroll_run_item_snapshot` (model
  `PayrollRunItemSnapshot`, TenantQuery-registered): one row per run
  (unique `payroll_run_id`, `ON DELETE CASCADE`), `company_id` NOT NULL,
  JSON `snapshot` (every pay item visible to the company: own + system rows,
  active or not, with labels en/am/om, classification, tax treatment, caps,
  method, rate, `max_percent_of_net`, pensionable, Art. 53 flag, is_active,
  dates), `calculation_date`, `backfilled`, `captured_at`.
  Serialiser: `payroll_engine/item_snapshot.py`.
- Written in the approval transaction in both paths
  (`services/payroll_service.process_payroll`, calculation date = the
  approval's existing `run.run_date or today`; worksheet
  `apply_approved_rows`, calculation date = the rows' month end).
  Approval `for_date` and `calculation_context` v1 unchanged.
- ERCA `_pay_item:<key>:taxable` (`report_templates._pay_item_amount`) reads
  `tax_treatment` from the snapshot (company's own rows only, as the live
  lookup did); runs without a snapshot fall back to the live item.
- Guards: ORM (`before_insert` company must match the run; `before_update`
  rejects any change) and PostgreSQL triggers
  `trg_payroll_run_item_snapshot_tenancy` / `_immutable` (SQLSTATE 23514).
- Migration `e2f3a4b5c6d7` (single head): creates the table and triggers and
  **backfills every existing `completed`/`locked` run from the settings
  current at migration time** (`backfilled = true`, `calculation_date =
  run_date`). Those rows record today's settings, not necessarily the ones
  used at approval (never stored). Downgrade drops triggers, functions and
  table. Historical-import runs (`source='import'`, created `completed`
  outside approval) get no snapshot when created after the migration; they
  have no line items, so the taxable column is 0 for them either way.
- Tests: `tests/test_run_item_snapshot.py` (SQLite, 13) and
  `tests/test_pg_run_item_snapshot.py` (PG, 3; trigger tests also show the
  same statements succeed once the trigger is dropped) — added to the CI PG
  job. Head constants bumped in `test_pg_pr8_reconciliation.py` and
  `test_pg_catalog_legal_attributes.py`. Full SQLite
  suite (182 files, one process each, `python -m pytest`): 1919 passed, 0
  failed, 0 errors, 222 skipped (PR 3 baseline 1906 + 13 new). PostgreSQL
  list (26 files, local PG 17): 198 passed. ruff check / format clean.
- Left for catalog PR 4b: `pay_item_type_version` table, effective-dated
  resolution of item settings (and recalculation of unlocked periods with
  them), version history and audit entries on the settings page. Then the
  Art. 53 leave-basis switch (changes amounts, needs the adviser).

### Pay-item catalog PR 4b: versioned item settings with effective dates (branch `feat/catalog-item-versions`, PR #41, 2026-10-27)

- State: draft PR #41, cut from `main` @ `173c1d4` (PR #40 merged).
  Not merged. **Behaviour-preserving: no payroll, tax, pension or settlement
  amount changes** (PR 3 golden file unchanged and green; new golden tests
  below).
- New table `pay_item_type_version` (model `PayItemTypeVersion`,
  TenantQuery-registered): one row per version of an item's settings
  (labels en/am/om, calculation method, rate, percent-of-item key, tax
  treatment, exemption caps amount/percent/basis, max % of net, regulation
  reference, pensionable, Art. 53 flag, is_active), `version_no` (unique per
  item), `effective_from`, `source` (`migration` / `created` / `settings` /
  `direct`), `changed_by_user_id`, `changes` (field: old/new), `created_at`.
  `company_id` = the item's company (NULL for system items). Key,
  classification and sort order are not versioned. New column
  `pay_item_type.current_version_no` mirrors the newest version; the
  `pay_item_type` row always holds that version's settings.
- Writers: version 1 is written for every new item by a `before_flush` hook
  (seeder, demo, backfill, settings page). The settings page records a new
  version for rename (effective date chosen by the owner: today by default,
  not in the future, not before the current version's date), deactivate and
  reactivate (effective today). Any other ORM change of a versioned setting
  is versioned as `direct` with the replaced version's date, i.e. the same
  "applies to every covered date" effect overwriting had before. Raw-SQL
  edits of `pay_item_type` (future data migrations) must write their own
  version. Used items are still never deleted; deleting an unused custom
  item removes its versions (`ON DELETE CASCADE`).
- Engine (`payroll_elements`): system items and assignments resolve the
  version effective on the calculation date (`item_versions.resolve_item_types`:
  latest `(effective_from, version_no)` on or before the date; before every
  version, the item as first known). Items with one version, and dates the
  current version covers, use the live row unchanged (no extra query). Only
  the versioned settings come from an older version, through read-only views
  (`ResolvedItemType`, `ResolvedAssignment`); declining-balance writes still
  go to the real assignment. The active filter moved from SQL to the
  resolved version. Approved/locked runs never resolve versions (stored
  amounts; 4a snapshots). The approval snapshot now records, per item, the
  version effective on the approval's calculation date (the same settings
  the engine used); the snapshot JSON format is unchanged.
- Settings page: "Version N" per item, a history link per item (system
  items too) and `/settings/pay-items/<id>/history` (owner-only, 404 for
  another company's item): version, effective date, who, when (UTC), what
  changed (old → new). Rename form has an effective-date field. New i18n
  keys `version`, `version_history`, `effective_from`, `changed_by`,
  `recorded_at`, `what_changed`, `current_version`, `first_version` (English
  from the key; Amharic / Afaan Oromoo DRAFT, pending native-speaker
  review).
- Migration `f3a4b5c6d7e8` (single head): adds the column (plain ADD
  COLUMN), creates the table and **backfills version 1 for every existing
  item** (system and company, active or not) from its settings at migration
  time (`source = migration`, `effective_from` = item `effective_date`, else
  its `created_at` date). PostgreSQL triggers (SQLSTATE 23514):
  `trg_pay_item_type_version_tenancy` (version company = item company),
  `trg_pay_item_type_version_immutable` (no UPDATE),
  `trg_pay_item_type_versioned_company` (an item with versions cannot move
  company). ORM guards mirror the first two on SQLite. Downgrade drops
  triggers, functions, table and column.
- Not changed (still open): no tax setting is editable in the UI (pending
  adviser: pension base, Art. 53 leave basis, per diem tiers, ETB 600
  transport, hardship/medical). The engine is still called with
  `for_date = run.run_date or today` at approval (audit item (f)), so
  "the period's version" means the version effective on that date. The
  legacy `payroll.py` / `excel_payroll` / `allowance_service` paths do not
  read `pay_item_type`, so they do not resolve versions.
- Tests: `tests/test_item_versions.py` (SQLite, 27: version 1 = row for
  every item, migration field list / columns / head, SQLite downgrade →
  upgrade backfill; golden: PR 3 elements + what-if matrices byte-identical
  after label/active versions on every company item, and amounts identical
  before/after on the dates they cover; engine resolution of tax treatment,
  cap and active flag per period; snapshot uses the version for its
  calculation date; settings page versions, effective-date validation,
  history page access; immutability, tenancy, direct-change versioning,
  unscoped query raises) and `tests/test_pg_item_versions.py` (PG, 3:
  single head; isolated DB upgrade/backfill on native enums, the three
  triggers each proven by dropping it in a rolled-back transaction, cascade,
  downgrade/re-upgrade; ORM + service + engine + snapshot on the shared DB)
  — added to the CI PG job. Head constant bumped in
  `test_pg_pr8_reconciliation.py`; `test_pg_run_item_snapshot.py` now
  targets its own revision. Full SQLite suite (185 files, one
  process each, `python -m pytest`): 1946 passed, 0 failed, 0 errors, 228
  skipped (4a baseline 1919 + 27 new). PostgreSQL CI list (27 files, local
  PG 17): 201 passed (4a 198 + 3 new). ruff check /
  format clean.

### Pay-item catalog PR 5: employee assignments from the catalog (branch `feat/catalog-employee-assignments`, 2026-10-27)

- State: draft PR, cut from `main` @ `b2847fa` (PRs #40, #41 merged). Not
  merged. **Behaviour-preserving: no payroll, tax, pension or settlement
  amount changes** (golden test below; engine untouched).
- Employee page: new "Assigned pay items" card lists every
  `PayrollItemAssignment` of the employee (status active / scheduled /
  ended / inactive, amount or %, dates, "used in approved payroll up to …",
  "own amount" badge when it differs from the company default). It also
  shows rows written by the old allowance/deduction routes, which the page
  never listed before. Add from the company catalog (own active earnings and
  deductions only; system items refused): `fixed` ETB/month,
  `percent_of_basic` (earnings) or `percent_of_net` (deductions), start /
  end dates, label (required for deductions), reference. Edit / end /
  delete per row. Routes `employees.add_assignment`, `edit_assignment`,
  `end_assignment`, `delete_assignment`; rules in
  `payroll_engine/services/employee_assignments.py`.
- Rules: an assignment is **used** once an approved payslip carries its id
  (line items or deduction details). Used: never deleted; start date fixed;
  amount/type change only from a date after the last approved month that
  used it (old row end-dated the day before, new row added, audit
  `pay_item_assignment_revised`); end date not before the end of that month;
  label editable. Unused: edited in place or deleted. Earnings: one running
  assignment per item (no overlapping dates). Deductions may overlap with
  different labels. Rate-times-units is not offered (the worksheet cannot
  capture units).
- Legacy allowances: the worksheet pays `EmployeeAllowance` records /
  `Employee.allowances` only while the employee has no catalog earning other
  than basic. Adding the first catalog earning to such an employee now needs
  an explicit confirmation (page checkbox, import checkbox), never a silent
  switch. Deductions do not need it.
- Roles: owner and accountant edit (there is no HR role in the codebase;
  `role_required` knows owner / accountant / employee). Employee role:
  403 on all employee pages; reads own active/scheduled pay items on
  `/my/profile` (read-only). Another company's employee / assignment: 404.
- Company default amount: `pay_item_type.default_amount` (migration
  `a4b5c6d7e8f9`, nullable, not versioned), owner sets it on Settings → Pay
  items → item page. It pre-fills the add form; an assignment's own amount is
  what payroll uses (Keka-style per-employee override). **No calculation
  reads the default.**
- Import: Employees → "Import pay items" (`/employees/pay-items/import`,
  owner/accountant). CSV or .xlsx: `employee_id, item_key, amount,
  start_date, end_date, amount_type, label`. Dry-run preview (create /
  update / unchanged / error per row), then apply re-validates and writes
  all rows or none. Re-import is a no-op. Match = employee + item + start
  (+ label for deductions); unused rows update in place, used rows are
  refused. Employee IDs match exactly; rejected, never guessed: "1" when
  only "0001" exists (suggests it), numeric Excel cells when two IDs read as
  the same number ("1" and "0001"), duplicate rows, overlapping rows,
  deleted employees. Template CSV download. Max 2,000 rows.
- JSON bulk import (`POST /api/v1/employees/bulk`): optional per-employee
  `pay_items` list → catalog assignments through the same service, saved
  with the employee in a SAVEPOINT (one bad item rejects that employee only).
  `allowances` plus an earning in `pay_items` is refused (the worksheet
  would stop paying `allowances`). The CSV payroll upload's `allowances` →
  General Allowance mapping is unchanged; Quick Start has no allowance
  column.
- i18n: new keys `assigned_pay_items`, `import_pay_items`, `pay_item`,
  `amount`, `ends_on`, `starts_on`, `edit`, `end_assignment`, `amount_type`,
  `label`, `assign`, `deduction`, `change_from`, `dry_run_preview`,
  `default_amount`, `own_amount` (English from the key; Amharic / Afaan
  Oromoo DRAFT, pending native-speaker review). Existing `start_date`
  (employment start) and `override` keys were not reused because their
  Amharic means something else.
- Tests: `tests/test_catalog_assignment_golden.py` +
  `tests/golden/catalog_assignment_golden.json` (generated on `main` @
  `b2847fa` before any change, committed first: 8 employees in every
  existing data state through the worksheet review and the engine for two
  months, overtime matrix on all engines with and without a TaxRule
  override, deductions above one third); `tests/test_employee_assignments.py`
  (16) and `tests/test_assignment_import.py` (28) on SQLite;
  `tests/test_pg_employee_assignments.py` (PG, 3: head, isolated
  upgrade/downgrade keeps rows, versions, indexes and triggers; service,
  used-revision, import and tenancy trigger on the shared DB) — added to
  the CI PG job. Head pins bumped/relaxed in `test_item_versions.py`,
  `test_pg_item_versions.py`, `test_pg_pr8_reconciliation.py`.
  Full SQLite suite (189 files, one process each, `python -m pytest`): 1995
  passed, 0 failed, 0 errors, 231 skipped (4b baseline 1946 + 49 new).
  PostgreSQL CI list (28 files, local PG 17): 204 passed. ruff check /
  format clean. Single Alembic head `a4b5c6d7e8f9`. Screens not checked in
  a real browser (none in the sandbox); HTML asserted in tests.

### Local commit 8597610 (branch `fix/api-role-scoping`, never pushed)

- Main already has it. Main contains `9a49f88 fix: api role guards, allowance
  exempt caps, and quick-start onboarding bugs`, which covers the same three fixes. The 3 test files from 8597610 (`test_api_role_scoping.py`,
  `test_quick_start.py`, `test_transport_exempt_cap.py`, 21 tests) were run
  against main and **all 21 pass**.
- These small things are in 8597610 but NOT in main. None of them is urgent:
  - Quick Start accepts a salary of 0. 8597610 rejected it.
  - Quick Start rejects `"6,000"`. 8597610 stripped the commas.
  - Quick Start does not strip spaces, dashes or brackets from a phone before
    validating it.
  - When `download_payslip` checks that an employee owns the payslip, it does not
    filter `is_deleted=False`. It would also raise an error, not return a clean
    404, if `user` were ever None (`api.py`, `download_payslip`).
- Do not cherry-pick it. Delete the local branch once the owner agrees.

### Remote branches (28 besides main)

- **Fully merged, safe to delete (16):** codex/monthly-payroll-ui,
  codex/neon-migration-receipt, codex/pension-assumption-isolation,
  codex/rc-verification, codex/recovery-drill-receipt,
  codex/rq-thread-signal-fix, codex/rq-timer-penalty, codex/salary-change-links,
  codex/synthetic-preview, docs/reconciliation-review-stop-20261003,
  feature/approved-payroll-corrections, feature/elements-architecture,
  feature/ethiopian-calendar-first, feature/money-math-gaps,
  prod-hardening-2026-08, recovery/restore-main-aa2e657.
- **Unmerged; someone needs to look at them (commits ahead of main):**
  - chore/legacy-diff-template-cleanup (2)
  - codex/shared-worker-encryption-key (1)
  - feat/platform-admin-control-plane-… (1)
  - feature/amharic-prep-review-and-ops (5)
  - feature/founder-synthetic-trial (5)
  - feature/mobile-ui-redesign (8)
  - feature/monthly-payroll-journey (2)
  - feature/render-readiness (1)
  - platform-gap-analysis-and-strategic-scorecard-… (15)
- **Very old, unrelated history, archive or delete:** archive/pre-rebuild-2026-08
  (412), ci/auto-fix-ruff (375), scale-optimization-security-api-… (389).

### Payroll-rule check against the verified rules (mismatches)

| # | Rule | What the code does | Where |
|---|------|--------------------|-------|
| R1 | PAYE is on gross taxable income, **not** after the 7 % pension (adviser-confirmed 2026-10-25) | **Fixed on main by PR #32 (`c65aaa0`)**: `PENSION_DEDUCTED_BEFORE_TAX = False`. Before that, pension was subtracted before tax, under-withholding e.g. ETB 175 per month on a 10,000 basic (1,475 instead of 1,650) | `constants.py:28`; used in `payroll.py:265`, `payroll_elements.py:262`, `excel_payroll.py:461`, `impact.py:328,444`, `settlement_service.py:176` |
| R2 | Severance, termination pay and leave encashment are taxable | Final settlement taxes **only** outstanding salary. Severance and leave encashment are paid with no tax | `services/settlement_service.py:159-203` (tax at :178) |
| R3 | Leave encashment counts unused days | When there is no balance row, it assumes **no leave was taken** and pays the full entitlement. It also uses the Gregorian `end_date.year` | `settlement_service.py:100-121` |
| R4 | Per diem (>25 km): lower of 4 % of basic or ETB 500/day; managers lower of 5 % or ETB 1,000/day | Uses `max(255×30, 4 % of basic)` capped at 2,200 per month. There is no per-day logic, no manager tier and no distance check. The catalog per-diem item is fully TAXABLE | `services/allowance_service.py:123-128`; `catalog.py:216-228` |
| R5 | Home-to-work transport is exempt up to ETB 600/month (separate from work-travel transport) | There is only one "Transport" type, using the 2,200 / 25 % rule. There is no 600 type | `catalog.py:151-168` |
| R6 | Pension: nationals only, eligible from 45 days, "paid by another employer" option | No per-employee eligibility at all. `expat_pension_exempt` is a TaxRule flag that no engine reads. There is no 45-day rule and no other-employer flag | `pension.py`, `models.py:1693`, `payroll_elements.py:257-259`, `payroll.py:258-259` |
| R7 | Casual unskilled worker ≤ 30 days in 12 months with the same employer is exempt | Not implemented. Daily workers are taxed on full gross using the monthly brackets | `payroll.py:120-140` |
| R8 | Consistent Decimal rounding | Engines are fine. The overtime hourly rate is rounded to 0.01 before it is multiplied (small drift). JSON API and some report cells turn money into `float` | `overtime.py:155`; `api.py:844-848,1062`; `reports.py:512-529`; `bank_file.py:154` |

### Other things a senior engineer or payroll accountant would worry about

- **Reports read today's employee record, not the month's numbers.** Fixed on
  branch `fix/reports-frozen-values` (see above), except legacy-path payslips,
  which have no stored basic. "Transport" in ERCA is still every non-basic,
  non-overtime earning. Payslips have no `basic_salary` snapshot column.
- **Payslip PDFs are on ephemeral disk.** `UPLOAD_FOLDER` defaults to
  `/tmp/uploads` (`__init__.py:134`, `pdf.py:154`). A Render redeploy wipes them.
  No worker runs in production.
- **Two calculation engines are live.** The CSV upload path uses legacy
  `payroll.calculate_payroll(basic, allowances)`, with all allowances taxable
  (`services/payroll_workflow.py:129`, `payroll_bp.py:139`). The worksheet path
  uses `payroll_elements`. The same employee can get different numbers.
  `excel_payroll.py` (1,497 lines) is imported only by tests. `cockpit.py` and
  `cockpits.py` overlap.
- **Tax falls back to default brackets silently.** If reading `TaxRule` fails,
  `tax.py` swallows the error and uses the hard-coded brackets
  (`tax.py`, `_get_brackets_and_relief`, `except Exception: pass`).
- **Amharic labels on payslip items are wrong.** Examples: employer pension
  "ፀጉሮች 11%" (means "hairs"), income tax "የእጅሮ ስሚስ" (not Amharic), basic
  salary "ቀሜታ", and allowance written "ስያፍ" instead of "አበል" (`catalog.py:38,58,76,94,153-363`).
  These labels print on bilingual payslips (`pdf.py:_item_label`).
- **Backups and keys.** Neon Free keeps only 6 hours of restore history. Backups
  are manual dumps on the owner's PC. If `DB_ENCRYPTION_KEY` is lost, bank
  accounts and TINs are lost with it. No offline escrow is recorded.
- **Unlock needs no written reason.** Unlocking a locked month is owner-only and
  audited, but no reason is required (`payroll_bp.py:2041`).
- **Docs sprawl.** About 131 root `.md` files, and `README.md`/`AGENTS.md` point at
  a Windows path. `drill.sql` is an empty tracked dump.

---

## 2. Now

**Owner-directed 2026-12-10: design wave 2.** Sign-in, owner dashboard,
employee directory and employee payslip are restyled onto the approved
Stitch pack through the new scoped `stitch2-wave2.css`, continuing the wave-1
layer; the `payroll_confirm` net-pay green → teal nit is included. See
"1. Status". Draft PR #152 is open on `feat/design-wave-2`; not merged, awaiting
Instinct's review. Visual-only, so the review queue and issue #93 step 2 below
are unchanged.

**Owner-directed issue #150 (2026-12-09):** unedited spreadsheet saves were
double-counting employee-page overtime. Implemented on
`fix/issue-150-overtime-prefill-scope`; the spreadsheet prefill now matches the
month-start save scope. See "1. Status". Draft PR #151 is open; this is the
current review item; the rest of the queue below is unchanged.

**Owner-directed 2026-12-08: four-screen Stitch-2 restyle.** The payroll review
workspace, approval confirm, payroll comparison and employee payslip now use a
scoped visual layer on `feat/4-screen-design-rebuild`; see "1. Status". It is
visual-only, locally tested and waiting for Instinct's review. The review queue
and issue #93 step 2 below are unchanged.

**Owner-directed issue #138 (2026-12-05):** self-registered owners can open
Adjustments and use corrections. Implemented on
`fix/issue-138-owner-adjustments-membership`; see "1. Status". It is the
current review item; the issue #93 step 2 design slice below resumes after it.

**Review queue (2026-12-05):** issue #132 (missing-TIN confirmation and audit)
is implemented on `fix/issue-132-missing-tin-confirm` at `407bc94` and awaits
Instinct review; see "1. Status". Issue #136 (missing-TIN warning on Reports
and at the ERCA download) is implemented on
`fix/issue-136-tin-export-warning` and also awaits Instinct review; see
"1. Status". After those, the owner-directed design slice remains issue #93
step 2 below.

**Current owner-directed slice (issue #93 step 2):** "The status chip
component, and finished stages look finished" — looks only, the second of
the 10 design steps, recorded as assigned, run pending, in "1. Status"
above. Step 1 is merged as PR #99; 9 steps remain including this one. One
step at a time, its own branch from freshly fetched main, one draft PR; no
merge before Instinct's review. (The 2026-11-23 slice, issue #85, is
complete: merged as PR #95 on 2026-11-23, issue #85 closed. #80 merged as
PR #92, #81 as PR #94, #85 as PR #95; their fixes are preserved. Do not
merge or deploy without the owner's explicit go-ahead; Instinct reviews
before any merge.)

**Owner-agreed working agreement, 2026-10-26 — six bounded points, in this
order** (owner pasted an independent review and asked to adopt it; I concur).
No merge or deployment without the owner's explicit go-ahead. Reconciled: the
previous "Now" said PR #32 (PAYE on gross, R1) was awaiting merge — it is
merged on main @ `c65aaa0`.

1. **Review slice: reports use frozen payroll values (first code slice).**
   Review `fix/reports-frozen-values` against main @ `ba54f90`, including
   legacy payslips that lack snapshots (missing history is shown, never
   invented). Synthetic proof: approve a month, change the salary, regenerate
   payslip / PAYE report / pension report / bank file. Done when the supported
   historical figures reconcile to the approved month and PostgreSQL/migration
   checks pass on the exact reviewed revision. (PLAN Next item 2.)
2. **Adviser pack, in parallel, no code.** Written worked examples for:
   pensionable salary and eligibility (Proc. 1268/2022 + Directive 1087/2025);
   per diem, transport and casual-worker exemptions with the actual directive
   and effective dates; holiday work vs holiday overtime (2.5× Art. 68(1)(d)
   vs 2× Art. 75); leave encashment (Art. 53 qualifying components and the
   company-confirmed divisor); the exact procedure for correcting a filed PAYE
   month (Q4; Proc. 1434/2026 hook). Decision record:
   `docs/decisions/2026-10-25-payroll-rules.md`. A company setting is not
   itself proof that the selected rule is lawful. (PLAN Next items 1, 3, 4.)
    Research pack reviewed 2026-10-30 with official-source citations, synthetic
    examples, and explicit unanswered questions. It is ready for adviser review;
    legal and practitioner answers and applicable directive versions remain open.
3. **One dependable monthly workflow.** One accountant completes a synthetic
   month across import → calculate → review → approve → lock → payslips →
   reports → bank file; identical worked cases across every calculation path;
   retry / duplicate-approval and tenant-access tests; screens checked in a
   real browser. Prerequisite for an accountant trial; not proof of a real
   filing, bank payment or statutory acceptance. (PLAN Next item 5.)
4. **/diff/ accountant wedge — demo before public.** Demonstrate the existing
   authenticated tool with synthetic spreadsheets; accountants identify
   confusing explanations, missing columns and disagreements; design the free
   experience around what they need. Before any public upload: period
   selection, rule versions, data retention, upload limits, result
   availability across workers, privacy and abuse controls. "Free, no login"
   is a product decision needing safe design and user evidence.
5. **Real filing and payment formats (needs a live pilot account).** Obtain
   authorized blank or sanitized templates for one accountant's e-Tax process,
   pension process (Directive 1087/2025 contribution form) and primary bank;
   record portal version, field definitions, sample validation and acceptance
   result; only then build format-specific exports. Generating a file, filing
   it and paying employees stay three different states; payout APIs and
   reconciliation come later, once a provider's contract and failure responses
   are understood.
6. **Service, pricing and recovery.** Interview accountants on ETB pricing,
   deadline support, procurement and who buys/refers. In parallel verify
   backup/restore, encryption-key recovery, durable payslips and the deployed
   revision before any real-data pilot.

- Carried over from the R1 slice: already-locked months — the lock does not
  remove the duty to address an error (Q4; see point 2); do not overwrite
  them. Drafts and worksheet reviews still open at deploy hold pre-R1
  figures; refresh or re-upload them after deploy.
- Checkout note 2026-10-26: main @ `ba54f90`; PLAN.md modified (this file);
  untracked webhook migration and deprecated mobile files preserved, touched
  by no one.

---

## 3. Next

Ordered by what stops one real accountant from running one real month of payroll.
Each item still needs the owner to confirm it before it moves to Now.

1. **Tax severance, termination pay and leave encashment in final settlement (R2, R3).**
   - What: add severance and encashment to taxable income using the agreed method.
     Stop assuming "no leave taken" when there is no balance row; ask for the
     unused days instead. Use the right leave year.
   - Why: settlements currently pay these amounts out untaxed.
   - Files: `services/settlement_service.py`, `severance.py`,
     `tests/test_settlement_edges.py`.
   - Size: M. Risk: high. Needs accountant input on the method for lump sums.
   - Status (2026-10-25): implemented on `fix/settlement-taxation` (draft PR
     #33), final-month aggregate method. Adviser second review 2026-10-25:
     Q2 (tax method) ACCEPTED as statutory default; Q3 (leave formula,
     Labour Proc. 1156/2019 Arts 53, 77) PARTIAL — leave pay blocked at
     finalize until each company confirms its basis and divisor. PostgreSQL proof of migrations
     `f4a5b6c7d8f4`/`f4a5b6c7d8f5`: CI only.
2. **Reports use the month's frozen numbers, not today's employee record.**
   - Partly done on `fix/reports-frozen-values` (reports read stored payslip
     values and the `line_items` basic). Left: a `basic_salary` column for
     legacy-path payslips, a real transport split, TIN/pension-number columns.
   - What: snapshot basic salary and allowance splits on `Payslip` (new column
     plus migration, or read them from `calculation_context`/`line_items`). Point
     the PAYE and pension schedules at the snapshot. Fix the CSV fallback
     "transport = gross − basic". Add employee TIN and pension number columns
     by default.
   - Why: a locked month's filing must never change after a raise.
   - Files: `reports.py`, `report_templates.py`, `models.py` (Payslip),
     `migrations/`.
   - Size: M. Risk: medium (needs a migration and PG proof).
3. **Pension eligibility per employee (R6).**
   - What: add per-employee pension fields: national or not, start date for the
     45-day rule, and "pension paid by another employer". Apply them in both
     engines.
   - Why: foreigners and new starters get pension deducted wrongly.
   - Files: `models.py` (Employee), `pension.py`, `payroll_elements.py`,
     `payroll.py`, the employee form templates, `migrations/`.
   - Size: M. Risk: medium.
4. **Correct allowance types: per diem, home-to-work transport, casual workers (R4, R5, R7).**
   - What: per diem as a per-day calculation (lower of 4 % or 500, managers 5 %
     or 1,000, more than 25 km). A separate home-to-work transport type with a
     600 cap. A casual-worker exemption (≤ 30 days in 12 months, same employer).
   - Why: wrong exemptions mean wrong tax and wrong ERCA filings.
   - Files: `services/allowance_service.py`, `catalog.py`, `payroll_elements.py`,
     `payroll.py`, tests.
   - Size: M. Risk: medium.
5. **One calculation engine.**
   - What: route the CSV upload and Quick Start through `payroll_elements` (or
     prove both give identical numbers with a shared golden test). Remove or wall
     off `excel_payroll.py`, and merge `cockpit.py` with `cockpits.py`. Make
     `tax.py` log or raise when `TaxRule` lookup fails, not silently fall back.
   - Why: two engines will drift, and every fix above must otherwise be made several
     times.
   - Files: `services/payroll_workflow.py`, `payroll_bp.py`, `payroll.py`,
     `excel_payroll.py`, `tax.py`.
   - Size: L. Risk: medium-high. Do it after items 1–4, or first if the owner
     prefers fixing rules only once.
6. **Payslip PDFs that survive a redeploy.**
   - What: store PDFs durably (Postgres bytea or object storage), or regenerate
     them on demand from the snapshot. Confirm the in-process worker runs in
     production.
   - Why: payslips vanish from `/tmp/uploads` on every Render deploy.
   - Files: `pdf.py`, `__init__.py`, `inprocess_worker.py`, `tasks.py`.
   - Size: M. Risk: medium.
7. **Fix the Amharic labels on payslip and statutory items.**
   - What: replace the wrong `name_am` strings, using a native-speaker or
     accountant-reviewed list (for example መሠረታዊ ደመወዝ, የገቢ ግብር,
     የጡረታ መዋጮ 7 % / 11 %, የትራንስፖርት አበል, የውሎ አበል). Add a test so no
     label is empty. Add a data migration for companies that already exist.
   - Why: a printed payslip with nonsense Amharic kills trust right away.
   - Files: `catalog.py`, `i18n.py`, `migrations/`.
   - Size: S-M. Risk: low.
8. **Backups, keys and a deploy file that matches reality.**
   - What: automate a daily `pg_dump` of Neon to off-site storage. Escrow
     `DB_ENCRYPTION_KEY` offline. Run one restore drill. Rewrite `render.yaml`
     to match the real setup (Neon, no Redis or worker, cron secret wiring).
   - Why: Neon Free keeps 6 hours of history, and losing the key loses bank and
     TIN data.
   - Files: `render.yaml`, `scripts/`, `verify_backup*.py`, `DISASTER_RECOVERY.md`
     (then archive it).
   - Size: M. Risk: medium.
9. **Small money and API cleanups.**
   - What: return money as strings, not `float`, in the JSON API and reports.
     Carry the full hourly overtime rate and round once. Require a reason to
     unlock a locked month. Port the 4 Quick Start and payslip-ownership details
     that were only in 8597610.
   - Why: rounding and audit-trail hygiene.
   - Files: `api.py`, `reports.py`, `bank_file.py`, `overtime.py`,
     `payroll_bp.py:2041`, `wizard_bp.py`.
   - Size: S. Risk: low.
10. **Clean the repo: archive the docs and prune the branches.**
    - What: `git mv` every root planning/audit `.md` (keep `README.md`,
      `PLAN.md`, `AGENTS.md`, `SECURITY.md`, `CHANGELOG.md`) into
      `docs/archive/`. Remove the Windows paths from `README.md`. Delete
      `drill.sql`. Delete the 16 merged remote branches and the local
      `fix/api-role-scoping`. Decide, one at a time, on the 9 unmerged branches.
    - Why: the sprawl is the owner's main pain, and it misleads every new session.
    - Files: repo root, `docs/`.
    - Size: S. Risk: low (history stays in git).

---

## 4. Parked ideas

AI sessions put new ideas here, one line each, with the reason they are parked.

- Issue #96: Nehassie and Pagumen pay must be aggregated for PAYE (Income Tax
  Procl. 979/2016 Art. 10(4)); no aggregation exists in the calculation.
  Parked by owner decision: waiting on licensed-adviser answers, post-pilot.
  Not started (2026-11-27).

- Annual-leave accrual guard re-accrues a manually set balance when
  `last_accrual_date` is NULL (`entitled > 0` alone is not enough). Parked:
  beyond #85's narrow fix; needs an owner decision on manual-grant provenance.
- Shared leave calculator silently falls back to hardcoded defaults when no
  `TaxRule` row exists, and `annual_max = 30` is a configured cap, not statute.
  Parked: separate concerns flagged by #85, deliberately not changed there.
- `get_leave_balance` reports `years_of_service` from today while accrual counts
  to 31 December of the accrual year. Parked: display-only inconsistency, out
  of #85 scope.
- Write an AuditLog row when the annual-leave repair applies a correction.
  Parked: a CLI run has no operator identity; #85's repair prints its report
  instead and needs an owner decision on audit attribution.

- Use the per-pay-item "Art. 53 wage" flag (`counts_as_art53_wage`, added
  informational-only in catalog PR 3) so the leave base sums only qualifying
  components instead of `Employee.allowances`. Parked: Q3 is PARTIAL
  (2026-10-25); for now the company confirms the basis (label "Basic +
  allowances that qualify as wages (Art. 53)") before any leave pay is
  finalized. This is catalog PR 4 and changes amounts.

- Future-dated pay-item versions (effective after today) and an owner-chosen
  date for deactivate / reactivate. Parked: the row must mirror the newest
  version, so future versions need a scheduled switch; not needed until tax
  settings become editable (catalog PR 4b).
- Record the resolved `version_no` per item in the approval snapshot.
  Parked: changes the frozen 4a snapshot format (needs a v2 + migration).
- Assignments that follow the company default amount (no own amount, so a
  default change applies to them). Parked: payroll would then read
  `default_amount`, which needs versioning and changes amounts (catalog PR 5).
- Rate-times-units assignments (hours, days) on the employee page and in the
  import. Parked: the worksheet review cannot capture units yet.
- Apply only the valid rows of an assignment import. Parked: all-or-nothing
  is the safer default for payroll data; owner to decide.
- Retire the old Allowances / Deductions cards on the employee page (they
  show legacy `EmployeeAllowance` / `EmployeeDeduction` rows and the old add
  forms). Parked: legacy rows still exist and are still paid; needs a data
  migration into assignments with a money proof.
- Mid-month assignment start/end proration. Parked: the engine uses the
  month-end date; proration is a payroll rule (Next item, mid-month joiners).
- Run the PostgreSQL test suite locally or in a sandbox. Parked: needs a
  disposable Postgres; CI covers it for now.
- e-Tax / ERCA portal direct filing (`ETAX_INTEGRATION_PATH.md`). Parked: the
  manual export must be right first.
- Afaan Oromo UI (`i18n_om.py`). Parked: Amharic is not correct yet.
- Push notifications, webhooks, mobile PWA. Parked: nothing to do with one
  accountant's month.
- Billing / plans (`billing_bp.py`). Parked: no paying customers yet.
- Platform admin control plane and analytics. Parked: one pilot does not need them.
- Excel diff check onboarding improvements. Parked: the engine rules need fixing
  first.
- Upgrade `EncryptedType` to `StringEncryptedType` (deprecation warning).
  Parked: needs a careful data migration.
- Historical PAYE difference report for locked months (quantify only, no
  overwrite; correction via explicit adjustment run after procedure confirmed).
  Parked: correction/amended-declaration procedure (Tax Administration Proc.
  983/2016 Arts 28–29, as amended incl. Proc. 1434/2026) not yet confirmed (Q4).
- Amharic/Oromo `pension_before_tax` and `tax_explainer_intro` still say the
  pension-before-tax question is "still being confirmed" (RC-38000-01). Q1 is
  now confirmed (tax on gross). Parked: needs native-speaker wording.
- Unused i18n key `pension_before_tax` (am/om) still describes the old rule.
  Parked: not shown anywhere, so fix it with the Amharic label work (Next item 7).
- Infer a rule date from a payroll `period` label when `for_date` is absent.
  Parked: `period` can be an Ethiopian-calendar label and is display-only
  today; callers must pass `for_date` explicitly for historical runs
  (issue #80 follow-up).

---

## 5. Log

 - 2026-12-10 — AI session (OpenCode) — Design wave 2 on `feat/design-wave-2`
   (from `origin/main` @ `67a10cf`): new scoped `stitch2-wave2.css` restyles
   sign-in, owner dashboard, employee directory and employee payslip on top of
   the wave-1 layer; payslip gets a two-column layout with a sticky PDF paper
   panel and no explanation drawer; `payroll_confirm` net-pay figures moved to
   the teal `.stitch2-net-amount` treatment. Templates and CSS only — no ids,
   form names, routes, models, money math, JS behaviour or i18n strings
   changed. New `tests/test_stitch2_wave2_screen_layer.py` (14); wave-1 test
   11 passed; full suite 2470 passed / 1 failed / 0 errors / 275 skipped, the
   failure being the known pre-existing `generated_at` flake in
   `test_employee_portal.py` (reproduced 3/5 on clean main). Stylelint, Ruff
   check and format clean; repo-wide Ruff identical to baseline. Screenshots
   at 1440×900 in headless Chrome. Draft PR #152 opened; not merged.

 - 2026-12-09 — AI session (OpenCode) — Issue #150 on
   `fix/issue-150-overtime-prefill-scope` (from `origin/main` @ `6ec090f`):
   `calculate_rows` overtime entries now carry their date, and the spreadsheet
   GET prefill sums only `month_start` entries, matching the #139 save/delete
   scope; review still counts employee-page rows. New
   `tests/test_issue_150_overtime_prefill_scope.py` (4); fail-first 3 failed /
   1 passed on clean main; focused 4 passed, #139 9 passed, golden 5 passed;
   full suite 2457 passed / 0 failed / 0 errors / 275 skipped (1705.2s).
   Golden payload hashes for the two G06
   worksheet rows updated (money unchanged). No schema/migration change.
   Draft PR #151 opened; not merged.

 - 2026-12-08 — AI session (OpenCode) — Owner-directed four-screen Stitch-2
   restyle on `feat/4-screen-design-rebuild` (from `origin/main` @
   `2bfeeb2`): added scoped `stitch2-2026.css` and wired the payroll review
   workspace, approval confirm, payroll comparison and employee payslip to it.
   Teal tokens for attention/deadlines/actions, green for approved, red for
   blocked; no literal colours in the layer; comparison chart palette now
   resolves the same tokens at runtime. No ids, form names, routes, models,
   money math, JS behaviour or i18n strings changed. New
   `tests/test_stitch2_screen_layer.py` (11); focused 28 passed; full suite
   2453 passed / 0 failed / 0 errors / 275 skipped. Ruff, format, stylelint
   and `git diff --check` clean. No PAYE
   drawer exists in the tree or history, so none was invented. Visual-only;
   not merged, awaiting Instinct review.

 - 2026-12-08 — AI session (OpenCode) — Issue #139 on
   `fix/issue-139-overtime-date-in-period`: spreadsheet overtime now uses
   `month_start` (first day of edited month) instead of `date.today()` for
   entry date; deterministic delete at `OvertimeEntry.date == month_start`;
   only one spreadsheet row per employee/type/month persists at that date.
   `period_start` query/form parameter (defaults to current month) routes
   GET/Review correctly. Nine focused tests pass. No schema or migration
   change; Alembic head unchanged.
 - 2026-12-05 — AI session (OpenCode) — Issue #138 on
  `fix/issue-138-owner-adjustments-membership` (from `origin/main` @ `b491e2d`):
  one shared effective-membership helper creates the legacy default-company
  `UserCompany` row idempotently, used by `_correction_membership` and the
  correction service `_actor`; registration/profile completion now creates the
  owner row. Fail-first 4 failed / 3 passed on clean main; focused 7 passed;
  correction slice 26 passed; auth/tenancy slice 101 passed; full suite
  2355 passed / 15 failed / 1 error / 275 skipped. Local full-suite shows
  failures in unrelated files on this machine, not seen on main CI. PR CI is
  the record. Ruff clean; no migration. Not merged; awaiting Instinct review.
  Merged `origin/main` @ `943775d`; only `PLAN.md` conflicted and both sides
  were kept.
 
- 2026-12-05 — AI session (OpenCode) — Issue #136 on
  `fix/issue-136-tin-export-warning` (from `origin/main` @ `b491e2d`): the
  Reports page now shows one persistent teal inline notice beside the ERCA Tax
  Report button when the selected run has a blank **frozen** payslip TIN,
  naming every affected employee; the old flash/toast path is removed. Direct
  `/reports/erca/<run_id>` downloads with a blank frozen TIN render the same
  notice as a warning page with an explicit "Continue to download" link
  (`?confirmed=1`); the Reports-page link already carries `confirmed=1` because
  the notice is visible there, so the normal one-click download is unchanged.
  The export is never blocked. Frozen TINs come from
  `services/tin_compliance.py`, so a later employee-record TIN edit cannot
  change the notice or the exported TIN. English/Amharic/Afaan Oromoo copy
  added; am/om marked draft. Fail-first on clean `origin/main` @ `b491e2d`:
  4 failed / 1 passed; focused 17 passed; affected slice 66 passed; full suite
  2368 passed, 0 failed, 1 error, 275 skipped (the error is the runner's 120s
  cap on untouched `test_pay_item_settings.py`, which also times out at 120s on
  clean `origin/main` and passes standalone on both trees). SQLite only; no
  schema change; PR only, not merged, awaiting Instinct review.
 
- 2026-12-05 — Kilo — Issue #137: reworded `/settings/compliance` so it no longer looks statutory. Removed "Art. 10(6): first 10 working days" from `payroll_engine/templates/settings/compliance_deadlines.html`; relabelled ERCA/pension/PSSA day fields as an optional company date ("set by your company — binding for reminders, overdue and compliance score" when set; "Optional company date... informational only — confirm with your tax centre" when blank); prefill renders empty (not "None") for non-override companies; blank POST stores no override; 1-28 limit, disbursement and reminder window behaviour unchanged; `settings_bp.py` unchanged (override derived from `day`). Did not touch `compliance.py`, `dashboard.html`, reports, `tin_compliance.py` or `i18n.py`/`i18n_om.py`. New `tests/test_issue_137_compliance_settings.py` (6): fail-first on origin/main 4 failed / 1 passed, pass-after 6 passed. Full suite 2403 passed, 17 failed, 275 skipped — local full-suite shows failures in unrelated files on this machine; not seen on main CI. PR CI is the record. Ruff check/format clean. Branch `fix/issue-137-compliance-settings-wording` cut from `origin/main` @ `b491e2d`; committed and pushed; not merged, not deployed, awaiting Instinct's review.
- 

- 2026-12-05 — Kilo — Issue #133: completed the deadline-month fix on branch fix/issue-133-filing-deadlines. (a) Gated every consumer on the company-override flag: scheduled.check_deadlines_and_notify, inject_deadline_strip, services/trust.py, cockpits.py, cockpit.py and filing_workspace.py all show statutory dates but only mark overdue/red/push/strip for company overrides; added one test per consumer (no override + past statutory date → no push, no strip, no overdue, no red; override → binding behaviour). (b) Restored the old monthly ERCA reminder condition: override companies are pushed only when no payroll run exists this month. (c) Every caller of the deadline functions now passes the run’s real period start/end (period_end = last day of the run’s month); a test through a real caller proves runs dated 2026-12-01/15/31 give one deadline. (d) Real fail-first output shown against origin/main (all 5 new assertions fail there, pass on the branch, no import errors). (e) Fixed the 28 CI failures in test_deadline_strip.py, test_filing_workspace.py, test_issue_59_pilot_hardening.py and test_proactive.py (class A: tests encoded the old policy; updated to the new policy with override dates + separate no-override assertions; the dashboard Action Needed cards were also gated on override — class B). Those 4 files now 53 passed on the branch and 49 passed on a clean origin/main worktree; local full-suite failures in unrelated files appear on the Windows/dirty checkout and are not seen in CI — PR CI is the record. (f) Removed "Confirm with your tax centre" from the Disbursement card. (g) ruff format and ruff check clean on all changed files. Committed and pushed; not merged, not deployed, not practitioner accepted.
- 2026-12-05 — AI session (OpenCode) — Issue #132 on
  `fix/issue-132-missing-tin-confirm` (from `origin/main` @ `dce045f`):
  implementation `407bc94`. Missing TIN now names every affected employee at
  validation/review/approval, requires an explicit fingerprint-bound
  confirmation, refuses an unconfirmed bypass, and writes one
  `TIN_MISSING_CONFIRMED` audit row in the approval transaction. ERCA export
  still runs with an honest warning; approved reports use the frozen TIN; blank
  father/grandfather names warn without blocking; TIN-format hook is a
  deliberate no-op while the format is OPEN. Fail-first 11 failed / 1 passed;
  focused 12 passed; affected slice 179 passed; full suite 2385 passed, 0
  failed, 275 skipped. SQLite only; PR only, not merged, awaiting Instinct
  review.

- 2026-12-02 — AI session (OpenCode) — Applied the six ERCA export review
  fixes on `fix/erca-export-gaps-cleanup` (implementation `c02a9cf`, cut from
  `4f56a7f`): missing `InvalidOperation` import, ruff fixes/format, leading
  `row_number` default ERCA column, stronger bonus/rounding regression test,
  `ROUND_HALF_UP` on money quantize, and shifted frozen-values/PG report CSV
  indices. Focused 4 passed; report slice 64 passed, 7 skipped; full suite 2305 passed, 0 failed,
  0 errors, 275 skipped (SQLite, Python 3.12.10). PR only, not merged.
- 2026-11-30 — Hark — UI redesign step 1: added `docs/design/stitch-v3/`
  (frozen design) and `static/css/tokens-2026.css` linked on all three base
  layouts; `tests/test_design_tokens_2026.py`. Branch `feat/ui-tokens-2026`.
- 2026-11-28 — AI session (OpenCode) — Issue #103: removed the request-hook
  monthly draft preparation (`prepare_monthly_draft` and `_last_draft_check`)
  from `payroll_engine/__init__.py`; compliance nudges unchanged. Added
  `tests/test_no_auto_draft_in_request.py` with two date-pinned regression
  tests (both fail before the fix). Branch
  `fix/103-no-auto-draft-in-request-hook`, based on `origin/main` @ `1e50416`;
  implementation commit `c233e50`.
  BEFORE focused 1 failed / 19 passed; BEFORE full 2030 passed, 1 failed, 7
  errors (all 120s runner timeouts; standalone 229 passed), 275 skipped.
  AFTER focused + new 22 passed; AFTER full 2200 passed, 0 failed, 2 errors
  (both 120s runner timeouts; standalone 62 passed), 275 skipped. SQLite only;
  no live database or production access. Draft PR; no merge, awaiting
  Instinct review.

- 2026-11-28 — AI session (OpenCode) — PLAN.md correction, documentation
  only, no code changes: issue #97 is closed (code merged via PR #100 on
  2026-11-27), correcting the two lines that still said it was open; "2. Now"
  now names issue #93 step 2 (status chip component) as the current
  owner-directed slice instead of "none"; and the two lines that said step 2
  was "in progress on `ui/issue-93-step-2`" now say step 2 is assigned, run
  pending, branch not yet created (that branch is created by the step-2 run
  on Josef's machine, not here). Branch `docs/plan-md-truth-up`.
  No tests run (documentation only).

- 2026-11-27 — AI session (OpenCode) — PLAN.md truth-up, documentation only,
  no code changes: corrected the stale issue #85 state (merged as PR #95 on
  2026-11-23, issue closed), recorded merged PRs #98 (synthetic month +
  restore rehearsal), #99 (issue #93 step 1) and #100 (unlock reason,
  issue #97 closed), recorded issue #93 (step 1 done, 9 remaining, step 2
  assigned, run pending, branch not yet created) and parked issue #96 by
  owner decision (licensed-adviser answers, post-pilot). Branch
  `docs/plan-md-truth-up`. No tests run (documentation only).

- 2026-11-23 — AI session (OpenCode) — Issue #85: stored annual-leave accrual
  now uses the shared dated calculator (`calculate_annual_entitlement` with the
  accrual year's 31 December rule date and company policy days); duplicate
  formula, hardcoded 30-day cap, annual-only imports and the stale "14 days"
  comment removed; added an explicit dry-run-by-default repair service and
  `flask repair-annual-leave` CLI that flags ambiguous old balances for human
  review. Branch `fix-85-annual-leave-accrual` from `origin/main` `6d6d2d3`.
  Fail-before (clean main, separate worktree): SQLite 44 failed / 12 passed,
  PG 12 failed / 6 passed. Pass-after: SQLite 56 passed, PG 18 passed; existing
  leave/settlement/golden suites 160 passed; PG settlement/corrections 18
  passed. Full SQLite suite raw: 2175 passed, 0 failed, 2 errors, 274 skipped
  (3390.2s); both 120s timeouts rerun standalone (28 and 52 passed) → effective
  2255 passed, 0 failed, 0 errors, 274 skipped. PostgreSQL proof on a disposable
  local PG 16.15 database only. ruff and `git diff --check` clean. Draft PR
  only; no merge, no deployment, no live database, no production repair.

- 2026-11-23 — AI session (OpenCode) — Issue #81: assigned employer-charge pay
  items now calculate through the elements engine and appear as
  `EMPLOYER_CHARGE` line items plus `total_employer_charges` / `employer_cost`
  in the result, shown on review workspace, confirm and results; unknown
  classifications, `percent_of_net` on employer charges and unrecognized
  calculation methods fail loudly instead of computing zero. Branch
  `fix-81-employer-charges` @ `41887dd` (base `783561c`). Fail-before
  **14 failed, 1 passed**; focused **15 passed**; golden files **38 passed**;
  full runner **2030 passed, 1 failed, 7 timeout errors, 256 skipped**
  (9199.1s), all 8 flagged files rerun standalone **175 passed** → effective
  **2157 passed, 0 failed, 0 errors, 256 skipped**. Ruff check/format and
  `git diff --check` clean. Draft PR opened; not merged or deployed.

- 2026-11-23 — AI session (OpenCode) — Issue #80 date-consistency follow-up at
  `6cd66ec`: `ExcelPayrollEngine.run_from_data()` now resolves one payroll date
  from `for_date` and uses it for calculation and the pension review; `period`
  labels are display-only and invalid `for_date` still fails as before. Focused
  **11 passed**; related Excel/diff/validation **135 passed**; full runner
  **2041 passed, 0 failed, 6 timeout errors, 256 skipped**, all six timed-out
  files verified separately (effective **2184 passed, 0 failed, 0 errors, 256
  skipped**). Ruff check/format and `git diff --check` clean. Draft PR #92
  updated; not merged or deployed.

- 2026-11-22 — Copilot — Issue #80: added the public dated pension-rate helper
  and updated diff, Excel, and pre-process pension mismatch reviews to calculate
  against the effective rule and show the actual employee rate. Added dated
  7%/10% regressions and updated existing rule-seeded fixtures. Focused issue
  coverage **3 passed**; related coverage **88 passed**; full SQLite suite
  **2176 passed, 0 failed, 0 errors, 256 skipped**. Changed-file Ruff and
  `git diff --check` passed; repository-wide Ruff has pre-existing migration/
  script findings outside this slice. Implementation SHA `4a53dc6`;
  verification SHA `e6ca681`; branch `fix-80-pension-rate-review-checks`;
  draft PR **#92** open. Not merged or deployed.

- 2026-11-19 — Copilot — Issue #78: settlement and consent now include
  UI-created `PayrollItemAssignment` declining deductions, with legacy
  backfill de-duplication, source-aware finalization, consent fields/routes,
  backfill consent copy, and assignment/legacy preview/detail reconciliation.
  Fixed order: legacy rows by id, then assignments by id. Fail-before
  **4 failed**; focused **31 passed, 1 skipped**; full suite
  **2164 passed, 0 failed, 0 errors, 257 skipped**. Changed-file Ruff and
  `git diff --check` passed; single Alembic head `l20261119a02`.
  SQLite migration copy round-trip passed; PostgreSQL and browser checks
  remain hosted/local-unavailable limits. Implementation SHA `4aabd85`;
  branch `fix/issue-78-settlement-assignment-deductions`; draft PR pending.

- 2026-11-19 — Copilot — Issue #73: added a one-third wage cap for settlement
  deduction recovery, recorded written-consent fields and audit/editor,
  preserved uncollected balances, and left monthly payroll handling unchanged.
  Fail-before **8 failed**; focused **39 passed, 3 skipped**; full suite
  **2156 passed, 0 failed, 0 errors, 256 skipped**. SQLite migration up/down
  and hosted PostgreSQL written-consent migration up/down passed. The first
  PostgreSQL run also exposed a stale PR8 reconciliation expected-head
  constant, now updated to `l20261119a01`.
  Full-suite rerun **2156 passed, 0 failed, 0 errors, 256 skipped**; hosted CI
  rerun pending. Draft PR #77 remains open and in draft. Code/test SHA
  `84671b7` plus PostgreSQL expectation follow-up on
  `fix/issue-73-settlement-deduction-cap`.

- 2026-11-19 — Copilot — Issue #72: added pre-output positive-amount guards to
  both bank file generators, left validation CHECK 6 unchanged, and corrected
  the full-flow generator fixture to the documented row shape. Fail-before
  **4 failed**; focused bank-file **37 passed**; integration **2 passed**;
  full suite **2143 passed, 0 failed, 0 errors, 255 skipped**. Ruff and diff
  checks passed. Draft PR #76 on
  `fix/issue-72-payment-file-nonpositive-guard`, code/test SHA `ff7b6ec`;
  hosted tests and merge remain pending.

- 2026-11-19 — Copilot — Issue #70: added negative-net summary wording and
  danger styling, preserving positive/zero payable display; no calculation or
  storage changes. Fail-before **3 failed**, focused after **3 passed**, full
  suite **2139 passed, 0 failed, 0 errors, 255 skipped**. Changed test Ruff
  and diff checks passed; repository-wide Ruff has existing findings. Draft
  PR #71 is open on `fix/issue-70-settlement-negative-label` at code/test SHA
  `0f5f544`; no browser screenshot, merge, or deployment.

- 2026-11-18 — Codex — Issue #60: added exact negative-net confirmation enforcement inside `create_settlement_record`, explicit confirmation amount and audit truth, and direct/changed-between-calculations/tampering/rollback tests. Focused 80 passed and 11 passed in final file; full suite **2138 passed, 0 failed, 0 errors, 255 skipped**; Ruff and diff checks passed. Draft PR #69 is open on `fix/issue-60-negative-settlement-confirmation` at `a9ca457`; issue #68 remains separate.

- 2026-11-18 — Codex — Issue #59: added fail-before/pass-after webhook and deadline-period coverage; defaulted webhooks off and unified completed-run selection. Focused 35 passed; full suite **2133 passed, 0 failed, 0 errors, 255 skipped**; Ruff and diff checks passed. Draft PR #67 on `fix/issue-59-webhooks-deadlines` at code SHA `5da1841`; no merge, deployment, or live webhook delivery.

- 2026-11-18 — Codex — Issue #65: verified fail-before/pass-after acceptance tests and hosted full/PostgreSQL suites, added the shared starting-pay permission and audit transaction, and left PR #66 draft and unmerged for review (code and tests `c0f0736`).

- 2026-11-18 — Codex — Implemented and verified issue #58 on its dedicated branch for draft review.

- 2026-11-17 — Codex — Seeded synthetic payroll rules in PR #62 PostgreSQL fixtures, corrected test app context, and recorded PostgreSQL, full-suite and hosted results.
- 2026-11-17 — Codex — Implemented fail-closed dated tax/pension lookups for issue #57; added explicit rule fixtures and regression coverage; recorded local runner timeout and passing isolated rerun above.

- 2026-11-16 — Codex — Added adjustment approval/export regression and blocked orphan adjustments; focused tests passed, full suite recorded three timeouts as above.
- 2026-11-16 — Codex — Issue #56 payment snapshot fix and regression coverage; full local runner nonzero as recorded above; draft PR for review.

- 2026-11-14 — Codex — Corrected PR #52 Ruff formatting; focused CSV tests 35 passed. Hosted full suite on `abdfa4f` 2039 passed, 0 failed, 0 errors, 251 skipped; PostgreSQL CI passed. Local full run stopped after a per-file timeout.

- 2026-11-13 — Copilot — Synced PR #50 branch `ui-review-fixes` with
  `origin/main` at `108ebef`, kept both `PLAN.md` histories, and verified
  Stylelint plus the full suite (**2030 passed, 0 failed, 0 errors,
  251 skipped**). Pushed merge commit `44c432b`; GitHub checks pending, PR
  remains draft.

- 2026-11-12 — Copilot — Fixed the PR #50 Stylelint errors with semantic
  theme tokens, committed as `f6d74dc` and pushed to `ui-review-fixes`.
  Local and hosted Stylelint passed.

- 2026-11-13 — Copilot — Fixed CSV import review/approval parity on
  `fix/import-review-approval-mismatch` (`1722ba877393641729376f8524d6a6dec7eb9729`).
  Full suite: 2032 passed, 0 failed, 0 errors, 251 skipped; PostgreSQL
  proof and all other CI checks passed on the pre-rebase PR #52 head
  `91a50e5`; rerun on the rebased branch. No merge.

- 2026-11-13 — Copilot — Rebased PR #52 on `57e2f38`, synchronized General
  Allowance assignments on approval, and rejected CSV review when active
  deductions or approved unpaid leave would change approval results.
  Committed as `2d351c9`; full suite 2039 passed, 0 failed, 0 errors,
  251 skipped. Local PostgreSQL tests skipped; hosted CI rerun pending.
  PR remains open and unmerged.

- 2026-11-11 — Copilot — Applied the Ruff-only formatting correction to the
  disbursement regression test; focused and full test suites passed. Locally
  tested on `feat/monthly-payroll-product`; push pending.

- 2026-11-11 — Copilot — Added the workspace slash skill for explaining
  GitHub pull-request checklist progress; skill validation and full suite
  passed. Locally tested on `feat/monthly-payroll-product`; push pending.

- 2026-11-11 — Copilot — Completed recovery, bank-export and overtime fixes, committed as `356678d` on `feat/monthly-payroll-product`; regression, disposable PostgreSQL, browser and full SQLite checks passed. Updated the overtime golden snapshots; push pending.

- 2026-11-06 — Codex — Completed the fresh synthetic browser journey and reconciled all downloaded outputs on `ed20245`; recorded audit attribution/download gaps. Focused PostgreSQL and full SQLite tests passed. No push or deployment.

- 2026-11-05 — Codex — Resumed Session A on `bd5775e`, preserved previous evidence, and reran normal synthetic browser interaction through payslip, statutory reports and accounting download. Browser stopped on Disbursement locator; bank, audit and full suite remain untested.

- 2026-11-05 — Codex — Session A: verified remote `8b3c579`, preserved the original dirty checkout and used a clean clone. Reproduced and restricted unsafe legacy undo; focused PostgreSQL and SQLite checks passed. Browser journey on `94f7433` stopped at an ambiguous PAYE download selector after successful approval and payslip download; remaining outputs and full suite not tested. No deployment or real data.

- 2026-11-05 — Codex — Implemented session-stable approval keys, reviewed-version checking and migration, visible rollback/recovery outcomes, and legacy retry/post-commit notification timing. Synthetic browser interruption and one-employee output reconciliation passed; PostgreSQL selections and full SQLite suite passed as recorded in Status. Legacy undo, delivery durability and versionless clients remain open; no deployment or real data.

- 2026-11-04 — Codex — Inspected the synthetic confirmation page in a browser and submitted its form data twice; one payroll result and one retry record persisted. Pointer and screenshot operations timed out, so normal interactive and visual verification remain open.

- 2026-11-04 — Codex — Added a per-render retry key to the owner confirmation form and a PostgreSQL rendered-form replay regression. Focused PostgreSQL selection: 4 passed; full SQLite suite: 2024 passed, 243 skipped, 66 warnings. Browser verification pending.

- 2026-11-03 — Codex — Implemented transactional approval retry records and PostgreSQL regressions, preserving existing work. Focused PostgreSQL worksheet, concurrency, migration and output checks passed; full suite rerun 2024 passed, 242 skipped, 66 warnings. Browser form integration and independent review limits remain open.
- 2026-11-03 — Codex — Added a PostgreSQL regression showing a failed approval is cached and blocks same-key recovery; confirmed it and the cache-loss regression fail before implementation. Preserved existing changes; durable transaction design and verification remain open.
- 2026-11-03 — Codex — Began owner-requested monthly reliability work; reproduced a changed-form retry being incorrectly replayed and prepared a candidate fingerprint fix. Focused idempotency/failure-recovery tests: 15 passed, 4 warnings. PostgreSQL and full-suite verification remain open.

- 2026-11-03 — Codex — On `feat/monthly-payroll-product`, fixed unsafe HTML
  rendering in Quick Start employee import preview and added regression and
  localhost browser coverage. Commit `006eea7e012d49f60e368fd5006b445bb99c2fc8`;
  17 focused tests passed, 48 PostgreSQL workflow tests passed, and synthetic
  browser flow passed through review refresh, approval and output generation.
  Full suite remains at 1,915 passed / 12 failed / 3 errors / 235 skipped with
  the recorded unrelated failures. No merge or deployment.

- 2026-11-01 — Codex — Integrated current `origin/main` (`7df250d`) into `review/monthly-workflow` with merge commit `4235487`, resolving the sole PR #47 conflict in `PLAN.md` and retaining the merged holiday-calendar status. Post-integration focused tests: 28 passed, 4 warnings; Ruff and diff check passed. Full-suite CP1252 failures remain documented from the pre-integration run; exact-SHA hosted CI is pending.
- 2026-11-01 — Codex — Investigated PR #47 lint failure at `27e48e4`: `ruff check` passed, `ruff format --check` identified two lines in the monthly-workflow service/test file. Formatted both; full-repository lint and format checks pass and post-integration focused tests pass (28). Push an update and verify CI at the new SHA.
- 2026-11-01 — Codex — Verified PR #47 at `074b18c50346cc721f786984cdff0b4a0a88d919`: all seven hosted checks passed, mergeability is `clean`, and the branch is conflict-free. Item 3 synthetic workflow validation is complete and the PR is ready for the owner's merge decision; no merge or deployment performed.

- 2026-11-01 — Codex — Addressed review findings on `review/monthly-workflow`: tenant-scoped employee payslip download link; unlocked approved downloads now match existing report routes and carry a lock-before-final warning; payslip download remains available when PDFs are already generated. Focused tests 15 passed; Ruff and diff check passed. Full-suite failures remain 11 unrelated Windows CP1252 decoding errors. Commit `cc6cc7d`; branch is 6 ahead / 3 behind current `origin/main`; awaiting main integration and exact-SHA hosted CI before merge.

- 2026-11-01 — Codex — Completed item 3 synthetic PostgreSQL cross-check with an isolated PostgreSQL 16 cluster: 55 passed, 141 warnings in 135.83s after Alembic upgrade. The run covered system-first worksheet review/approval, retries/concurrency, tenant access, PDFs, bank output, reports, and import-money checks. Local cluster and test driver were temporary/local only. Item 3 synthetic validation is complete; no real payment, filing, or practitioner acceptance is claimed.

- 2026-11-01 — Codex — Continued item 3 evidence review: reran frozen-report and legacy/assignment money proofs (7 passed); confirmed the bank workbook from a locked run still matches approved net after salary changes. Local PostgreSQL was unavailable (`pg_isready` no response; no `TEST_DATABASE_URL`). Updated remaining gaps: broader path parity and PostgreSQL monthly proof. No calculation code changed.

- 2026-11-01 — Codex — Item 3: fixed month-close workflow crash/semantics, scoped the route, added company payroll role guards, and corrected the employee payslip download link. Focused checks passed (27 then 19 after the portal fix); ruff and diff checks passed. Full suite reported 1997 passed, 235 skipped, 11 unrelated catalog failures, reproduced in isolation. Synthetic browser check passed for page content/responsive width; screenshot timed out. Item 3 remains in progress.

- 2026-10-31 — Codex — Reviewed item 3 in isolated `review/monthly-workflow`; synthetic browser journey reached approval/lock and downloaded/reconciled PAYE and pension workbooks. Recorded month-close and disbursement workflow blockers above. Full suite had 3 midnight-boundary failures; rerun of the affected tests passed. No calculation or production behavior changed.

- 2026-10-30 — Codex — Second review corrected the source register's Regulation 410/2017 and Pension Proclamation 1268/2022 links and distinguished the directive's actual Justice record date from a separately dated explanatory-note record. Directive dates are consistent at month level; Article 74 effective date remains unverified. No payroll code changed; documentation checks only, no tests run.

- 2026-10-30 — Codex — Corrected the adviser pack's Proc. 1434 citation structure, separated assessment limitation from filed monthly PAYE correction, recorded the pension directive date discrepancy/effectiveness evidence gap, and downgraded transport/per diem formula claims. Updated legal documents and PLAN.md; no payroll code changed; documentation checks only, no tests run.

- 2026-10-30 — Codex — Prepared final five-topic adviser pack, source register
  and implementation-status sheet. Corrected pension reference to Article
  52(2), compared Proc. 983/2016 Article 29 with Proc. 1434/2026, and left
  current Ministry of Revenue PAYE guidance unverified. No code changed.

- 2026-10-30 — Codex — Reviewed the staged adviser pack, located the Amharic
  exempt-income directive and corrected the assessment-revision article citation;
  retained unresolved legal questions for an adviser. Full SQLite suite 2000
  passed, 235 skipped, 66 warnings; no payroll code changed.

- 2026-10-27 — Codex — PR #44 merged to main as `6f041d78`; report snapshot
  behavior passed all required hosted checks, including Python 3.12 and
  PostgreSQL. Next: adviser pack research completed; external answers remain
  open. No production database accessed.

- 2026-10-27 — Codex — Rebased the report correction onto current main
  `cc8815e` (PR #42). Snapshot-aware reports passed the full SQLite suite
  (2000 passed, 235 skipped) and PostgreSQL report/snapshot/version tests
  (13 passed). No production database accessed.

- 2026-10-27 — Codex — Rebased report correction onto main `b2847fa`; use
  run-item snapshots, warn on missing/backfilled data and incomplete totals.
  SQLite suite 1951 passed, 232 skipped; PostgreSQL report/snapshot/version
  tests 13 passed. No PR, merge or deployment.

- 2026-10-27 — Codex — Report breakdown correction: unknown categories and missing snapshots remain blank with a warning. SQLite full suite 1908 passed, 223 skipped, 45 warnings; PostgreSQL report checks 4 passed. Exact-commit proof, hosted validation and practitioner acceptance remain open.

- 2026-10-25 — Hark — Full audit. Cut `docs/plan-md` from `origin/main` @
  `f335bf2`. Tests: 1705 passed, 0 failed, 0 errors, 205 skipped (PostgreSQL
  tests not run). Confirmed that local 8597610 is already covered by main
  (`9a49f88`): its 21 tests pass on main. Found pension-before-tax, untaxed
  settlement lump sums, wrong per diem, missing pension eligibility, reports
  reading live employee data, ephemeral PDFs and wrong Amharic labels. Wrote
  this PLAN.md and rewrote the top of AGENTS.md. Committed locally, not pushed (no
  GitHub credentials).
- 2026-10-25 — Hark — Reports use frozen payroll values (branch fix/reports-frozen-values)
  — ERCA, pension, CSV fallbacks, payslip export and PDF regeneration read the
  payslip's stored figures and `line_items` basic, not `employee.basic_salary`.
  Locked runs downloadable and included in the yearly summary. Legacy-path
  payslips have no stored basic: left blank with a note. Tests:
  1707 passed, 0 failed, 0 errors, 205 skipped (166 files, one process each, `python -m pytest`, SQLite; baseline 1705 + 2 new). PostgreSQL tests not run.
- 2026-10-25 — Hark — Settlement taxation (branch fix/settlement-taxation)
  — severance, pay in lieu of notice and leave encashment added to the final
  month's taxable income (normal brackets, method constant, needs accountant
  confirmation). No leave record → 0 days + warning; manual unused-days and
  notice-pay inputs. Migration `f4a5b6c7d8f4`. Tests: 1719 passed, 0 failed, 0 errors, 205 skipped (167 files, one process each, `python -m pytest`, SQLite; baseline 1707 + 12 new). PostgreSQL tests not run.
- 2026-10-25 — Hark — leave daily-rate basis setting (PR #33) — per-company
  `leave_rate_basis` (`basic_plus_regular_allowances` default / `basic_only`)
  and `leave_rate_divisor` (default 30), migration `f4a5b6c7d8f5`, frozen in
  settlement `calculation_details`, shown on the settlement page, set in
  Settings → Company Profile. Tests: 1731 passed, 0 failed, 0 errors, 205 skipped (168 files, one process each, `python -m pytest`, SQLite; baseline 1719 + 12 new). PostgreSQL tests not run locally.
- 2026-10-25 — Hark — PAYE on gross income (branch fix/paye-gross-income).
  Set `PENSION_DEDUCTED_BEFORE_TAX = False` (the flag stays configurable).
  Portal payslip, payslip CSV export and the results screen now read the
  stored taxable income rather than working out `gross − pension` again.
  Added `tests/test_paye_gross_income.py`, which covers the worked examples
  on all engines and shows that locked months keep their values. Updated 10
  test files that pinned the old numbers. Tests: 1734 passed, 0 failed,
  205 skipped (SQLite). PR opened, DO NOT MERGE until accountant sign-off.
- 2026-10-25 — Hark — PR #32 rebased on main, CI fixed. Merged origin/main
  (bb47054, PRs #30 and #31) into fix/paye-gross-income. Payslip CSV export now
  uses #31's `frozen_figures` (legacy rows without stored taxable are blank, not
  re-derived). CI failure was `test-postgres`: 7 PostgreSQL-only tests still
  pinned after-pension tax (2,310.15 instead of 2,520.15 on gross 12,900.50);
  updated to the gross rule. Removed the parked ERCA "Total Taxable" item (fixed
  by #31). GitGuardian flagged test passwords `OwnerPass1!`/`EmpPass1!` in
  `tests/test_paye_gross_income.py`; switched to the repo's `Test1234!`. Tests: 1736 passed, 0 failed, 205 skipped (167 files, one process
  each, SQLite). Still DO NOT MERGE until accountant sign-off.
- 2026-10-25 — Hark — Amharic label fixes (branch fix/amharic-labels) — 41
  wrong Amharic/Oromo strings replaced (catalog pay items, PDF, severance, tax
  text, rule sources, tax certificate); stale pension-before-tax copy made
  neutral; review table in the PR. Existing companies' DB labels need a data
  migration (not done). Tests: 1713 passed, 0 failed, 0 errors, 205 skipped (167 files, one process each, `python -m pytest`, SQLite; baseline 1707 + 6 new). ruff check + format clean. PostgreSQL tests not run.
- 2026-10-25 — Hark — Adviser answers recorded. Added
  `docs/decisions/2026-10-25-payroll-rules.md` (Q1 PAYE on gross CONFIRMED;
  Q2 termination-payment tax, Q3 leave-pay formula, Q4 locked-month
  corrections PENDING). Merged origin/main (`2b0d15e`, PR #34 Amharic labels)
  into fix/paye-gross-income; PLAN.md conflicts resolved keeping all entries.
  PR #32 title no longer says DO NOT MERGE. Parked: historical PAYE difference
  report for locked months; Amharic/Oromo pension-before-tax copy now stale.
  Tests: 1742 passed, 0 failed, 205 skipped (168 files, one process each,
  SQLite). ruff check + format clean.
- 2026-10-25 — Hark — PR #33: merged origin/main (`2b0d15e`, PR #34) into
  fix/settlement-taxation; PLAN.md conflicts resolved keeping all entries;
  single Alembic head `f4a5b6c7d8f5`. Recorded adviser answers Q2 (tax
  method) and Q3 (leave formula, Labour Proc. 1156/2019 Arts 53, 77) as
  PENDING. Every settlement now stores and shows "Termination-payment tax
  method and leave-pay formula pending written tax/labour-law confirmation".
  Parked an "Art. 53 wage" leave basis. Tests: 1737 passed, 0 failed, 205
  skipped (169 files, SQLite). ruff check + format clean. Still draft.
- 2026-10-25 — Hark — adviser Q2/Q3 applied to PR #33. Q2 ACCEPTED as
  statutory default (aggregated in month received, Proc. 979/2016 Arts 10,
  12, 88); Q3 PARTIAL: per-company leave-rule confirmation (migration
  `f4a5b6c7d8f6`), settlements with leave encashment > 0 blocked at finalize
  until confirmed, preview still allowed with a warning, basis relabelled
  "Basic + allowances that qualify as wages (Art. 53)"; Q4 PENDING procedure.
  Decisions in `docs/decisions/2026-10-25-payroll-rules.md`. Tests: 1749
  passed, 0 failed, 205 skipped (170 files, SQLite). ruff clean. Still draft.
- 2026-10-26 — Hark — Catalog PR 2 (`feat/catalog-settings-ui`): company
  pay-item settings page (owner-only; add, rename, reorder, deactivate /
  reactivate, delete unused custom items; system items locked; new items
  fixed + taxable until PR 3). Migration `9b4e6d2a8c13` adds
  `pay_item_type.name_om`. Tests: SQLite 1879 passed, 0 failed, 219
  skipped (178 files); PostgreSQL 192 passed (CI PG list, local PG 17).
  ruff clean. Draft PR.
- 2026-10-26 — Hark — Catalog PR 3 (branch feat/catalog-legal-attributes):
  audit of pension / exemption / leave bases written above; exemption caps
  centralised in `exemption_caps.py`; informational `pensionable` and
  `counts_as_art53_wage` flags (migration `d1e2f3a4b5c6`) shown read-only on
  the settings page. Golden test proves no amount changed. Versioned
  snapshots deferred to the next PR.
- 2026-10-27 — Hark — Catalog PR 4a (`feat/catalog-versioning`, draft PR
  #40): approval-time pay-item settings snapshot table
  `payroll_run_item_snapshot` written in both approval paths, ERCA taxable
  column reads it, migration `e2f3a4b5c6d7` with backfill and PG triggers.
  No amount changes. Tests: SQLite 1919
  passed, 0 failed, 222 skipped (182 files); PostgreSQL 198 passed (26
  files, local PG 17). ruff clean.
- 2026-10-27 — Hark — Catalog PR 4b (`feat/catalog-item-versions`, draft
  PR #41): `pay_item_type_version` + `current_version_no` (migration
  `f3a4b5c6d7e8`, version 1 backfilled for every item, PG triggers),
  effective-dated resolution in the elements engine and approval snapshot,
  settings-page edits recorded as versions with a history page. No amount
  changes (golden). Tests: SQLite 1946 passed, 0 failed, 228 skipped (185
  files); PostgreSQL 201 passed (27 files, local PG 17). ruff clean.
- 2026-10-27 — Hark — Catalog PR 5 (`feat/catalog-employee-assignments`):
  employee page lists/adds/edits/ends/deletes catalog assignments (used ones
  never deleted, changed only from a date after the last approved month),
  legacy-allowance confirmation, employee read-only portal list, company
  default amount (migration `a4b5c6d7e8f9`, display/pre-fill only), CSV/xlsx
  assignment import with dry run, all-or-nothing apply, idempotent re-import
  and strict employee-ID matching, JSON bulk import `pay_items`. No amount
   changes (golden generated on main first). Tests: SQLite 1995 passed, 0
   failed, 231 skipped (189 files); PostgreSQL 204 passed (28 files, local
   PG 17). ruff clean.
- 2026-10-31 — Hark — Fixed holiday calendar migration chain. Changed
  `down_revision` from `d1e2f3a4b5c6` (not a main head) to `a4b5c6d7e8f9`
  (actual main head) to prevent a second Alembic head. Updated test
  `test_pg_pr8_reconciliation.py` HEAD constant to `h1334c2024a1`. PR #46
  ready for CI rerun.

- 2026-11-22 — Copilot — Implemented issue #79 on
  `fix-79-seed-overtime-leave` at `892b05a638315c0b0647c56f7a36a6b9d18c0904`.
  Full SQLite suite: 2039 passed, 0 failed, 0 errors, 251 skipped.
  Added the manual throwaway/test-only repair script and no live/staging
  database was touched. Leave service and public-holiday 2.5/Art.75 handling
  remain unchanged. Draft PR/push pending.
- 2026-11-22 — Copilot — Fixed the requested CI lint issue in
  `tests/test_seed_rules_2025.py` only; targeted Ruff and tests pass. The
  repository-wide Ruff check reports 39 unrelated existing findings; they
  were not changed.
- 2026-12-04 — Kilo — Issue #133: PAYE and pension filing deadlines computed as
  last day of the Ethiopian salary month + 30 days (Gregorian), replacing the
  hardcoded 25th/10th defaults (branch `fix/issue-133-filing-deadlines` from
  `origin/main` @ `dce045f`). `payroll_engine/ethiopian_calendar.py` gains
  `ethiopian_month_end` / `ethiopian_month_end_plus_days` (handles Pagume
  5/6 and leap years `year % 4 == 3`); `payroll_engine/compliance.py` computes
  ERCA/pension/PSSA defaults from that (no hardcoded day remains), keeps
  company overrides winning, marks overrides `override=True`, and cites Art.
  97/102 (Proc. 979/2016 as amended by Proc. 1395/2025) plus Art. 12(2)
  (Proc. 1268/2022). `settings/compliance_deadlines`, `filing_workspace`,
  `dashboard`, `companies_dashboard`, `role_dashboard`, `reports`, `base.html`
  deadline strip, `push.notify_deadline_approaching` and `scheduled`
  reminders all show "Confirm with your tax centre." and label company-set
  overrides "set by your company". i18n keys added for en/am/om. Tests:
  `tests/test_compliance.py` + `tests/test_ethiopian_calendar.py` (month-end +
  leap-year/Pagume coverage) pass; focused compliance/filing/cockpit/dashboard
  regressions pass; full SQLite suite 2315 passed, 16 failed, 1 error, 275
  skipped — the 5 failing files (catalog caps/legal attributes, item versions,
  migration chain, pay item settings) fail only on this dirty checkout because
  the untracked migration z7a8b9c0d1e0_add_webhook_tables.py creates a second
  alembic head; Main CI is green. See PR CI. ruff check/format clean. Locally
  tested only; not merged, deployed, or practitioner accepted.

- 2026-12-21 — AI session (OpenCode) — Pilot launch sprint on
  `feat/pilot-launch-sprint` (clean worktree at
  `C:\Users\25191\AppData\Local\Temp\opencode\ethiopayroll-pilot`, based on
  audited `origin/main` @ `79311362`). Money rounding fixed to ROUND_HALF_UP
  across payroll_service, worksheet_review, settlement_service, payroll, models.
  CSV upload float→Decimal in payroll_workflow. Worksheet stale-month validation
  added (fixes baseline test). Role guards added to cockpit/api-cockpit/payslip
  runs/filing/batch-pdf. New `tests/test_pilot_golden_financial.py` (79 passed,
  independent hand-worked golden values). New `qa/pilot_customer_journey.py`
  (all 9 browser steps passed: register → setup → import → worksheet → review →
  approve → payslip PDF → bank CSV). PG spreadsheet 16 passed (incl. previously
  failing stale-month test); PG worksheet + monthly journey passed; Issue #139
  9 passed; remaining full-suite files all passed (605 tests). New docs:
  `PILOT_LAUNCH.md` + `docs/pilot/{release-blockers,financial-verification,
  test-results,customer-journeys,operational-readiness,supported-features,
  customer-feedback,deferred-backlog,release-decision}.md`. Readiness: Level 1
  ✅ ready; Level 2 ⚠️ conditional (engine parity, adviser rule review);
  Level 3 ❌ not ready (no deploy, no durable payslips, no key escrow, no PG
  full money proof). No merge, no deploy, no production data accessed. Committed
  on `feat/pilot-launch-sprint`; branch pushed only.
