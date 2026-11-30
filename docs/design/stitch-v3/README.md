# EthioPayroll design — Stitch v3 (frozen 2026-11-30)

Reference design for the UI redesign. Owner approved this version on 2026-11-30.
The HTML files are static mockups with **sample numbers**; they are not app code.
Real screens are rebuilt as Jinja templates and read real data from the engine.

- `ethiopayroll_design_system.md` — colours, type, spacing, shapes (source of `payroll_engine/static/css/tokens-2026.css`)
- `html/` — 27 screen mockups (open in a browser)
- `screens/` — screenshots of each mockup

## Rules for anyone building from this design
1. Never copy a number from a mockup. Every figure comes from the engine or the approval snapshot.
2. A screen whose backend does not exist yet stays hidden (no dead buttons) until its backend PR lands.
3. Adviser status on the statutory rules page must come from real sign-off records, not hard-coded text.
4. Statutory arithmetic, tenant scoping and locked-run facts are untouched by UI work.

## Known mockup issues (fix in code, not in the design)
1. Final settlement: PAYE on ETB 18,200.00 is ETB 4,320.00 (mockup shows 3,845.00). Severance and leave pay
   are taxable since PR #33, so the screen must use the engine's settlement tax method. Art 53 leave basis is adviser-pending.
2. Attendance: "Over 30% cap" is not a legal rule. Flag the statutory overtime limits (Proclamation 1156/2019 Art 67,
   confirm hours with the adviser) instead.
3. Chaltu's sample overtime hours do not match the ETB 6,800 overtime amount (mock data only).
4. Audit log mock shows a consent uploaded while the run is still blocked, and an actor named like an employee.
5. Compare runs header says "+2 new hires" but lists one.

## Build order
1. Tokens and shared components (this PR: `tokens-2026.css` re-skins existing screens, no layout change)
2. Sidebar (one menu filtered by role), mobile shell, single compliance bar
3. Re-skin existing screens: dashboard, employees, run review, payslip, settings
4. New backend + screen together: Explain PAYE drawer (from snapshots), bulk employee import, setup checklist,
   rule sign-off records, mark filed / confirmed paid, departments, manager role, correction runs
