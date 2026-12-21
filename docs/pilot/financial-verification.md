# Financial Verification — EthioPayroll Pilot Launch

**Branch:** `feat/pilot-launch-sprint`
**Status date:** Mon Dec 21 2026
**Standard:** Money is `Decimal`, never `float`. Quantize to 0.01 with `ROUND_HALF_UP`, round once per step. Money columns are `Numeric(12,2)`.

## Rounding policy (executed fix)

All money `quantize` calls now specify `ROUND_HALF_UP` explicitly. Previously several code paths used the default `ROUND_HALF_EVEN`, which can drift by a cent on half-cent boundaries.

Files changed:
- `payroll_engine/services/payroll_service.py` — leave reductions, percentage deduction, final net
- `payroll_engine/services/worksheet_review.py` — sick/unpaid leave, absence reduction, bonus
- `payroll_engine/services/settlement_service.py` — settlement amounts, prorated salary, negative-net confirmation
- `payroll_engine/payroll.py` — effective tax rate
- `payroll_engine/models.py` — `EmployeeDeduction.calculate_deduction` percentage

## Statutory rules applied (from documented policy, not from production engine)

| Rule | Value | Source |
|---|---|---|
| PAYE brackets (monthly, 2025) | 0–2000 @ 0%, 2001–4000 @ 15%, 4001–7000 @ 20%, 7001–10000 @ 25%, 10001–14000 @ 30%, 14001+ @ 35% | Proclamation 1395/2025; `tests/test_tax.py` |
| Personal relief | 0 (removed per Proclamation 1395/2025) | `tests/conftest.py`, `docs/decisions/2026-10-25-payroll-rules.md` |
| Pension (employee) | 7% of basic only | `docs/PENSION_BEFORE_TAX_RC38000_01.md`; RC-38000-01 closed |
| Pension (employer) | 11% of basic only | same |
| Pension deducted before tax | False — PAYE on gross taxable before 7% employee pension | `constants.py:34`, RC-38000-01 |
| Overtime multiplier — day (weekly rest) | 1.50× | `overtime.py:30-35` |
| Overtime multiplier — night | 1.75× | `overtime.py:30-35` |
| Overtime multiplier — holiday (weekly rest) | 2.00× | `overtime.py:30-35` |
| Overtime multiplier — rest_day_holiday (public holiday) | 2.50× | `overtime.py:30-35` |
| Overtime limits | day 4h, week 12h, month 20h, year 100h | `overtime.py:38-44` |
| Overtime divisor | 208 (26 × 8) | `overtime.py:38-44` |
| Transport exemption | Lower of ETB 2,200 or 25% of basic, rounded to cents | `exemption_caps.py:65-73` |
| Home-to-work transport | ETB 600 defined only, not applied | `docs/decisions/2026-10-25-payroll-rules.md` |
| Hardship | PARTIAL exempt, no caps (fully exempt in elements engine) | `catalog.py` |
| Per diem | Legacy formula `max(daily*30, basic*4%)` capped at 2,200 — UNREVIEWED | `docs/decisions/2026-10-25-payroll-rules.md` |
| Worksheet absence | Post-tax reduction | `docs/SYNTHETIC_MONTH_ACCEPTANCE.md` |
| Sick leave | Tiered: first 30 days at 100%, next 30 at 50%, then unpaid | `worksheet_review.py:_leave_reductions` |

## Golden values (independently derived, not from production engine)

`tests/test_pilot_golden_financial.py` contains 79 tests with literal expected values worked by hand:

**PAYE schedule** (20 boundary cases): e.g. 2,000 → 0.00, 2,500 → 75.00, 4,000 → 300.00, 10,000 → 1,650.00, 14,000 → 2,850.00, 25,000.50 → 6,700.18, 100,000 → 32,950.00, 1,234,567.89 → 430,048.76.

**Pension** (10 cases): e.g. basic 10,000 → employee 700.00 / employer 1,100.00; basic 25,000.50 → 1,750.04 / 2,750.06; basic 1,234,567.89 → 86,419.75 / 135,802.47.

**Overtime** (20 cases): e.g. basic 10,000, day 4h → 288.46; basic 20,800, night 3.5h → 612.50; basic 8,333.33, rest_day_holiday 1.5h → 150.24.

**Complete legacy payroll** (16 cases): e.g. basic 10,000 + allowances 2,000 → gross 12,000, tax 2,250.00, pension 700.00/1,100.00, net 9,050.00. With transport exemption 2,200 on basic 10,000 → taxable 10,800, tax 1,890.00, net 10,410.00.

**Elements engine** (8 cases): covers transport cap rounding, hardship full exemption, housing/medical/food taxable, overtime, sick reduction. e.g. basic 10,000 + transport 5,000 + hardship 700 + housing 1,500 → exempt 2,900.00, gross 17,200, taxable 14,300, tax 2,955.00, net 13,545.00, employer cost 18,300.00.

**Transport exemption cap** (6 cases): e.g. basic 1,000.01 transport 500 → exempt 250.00; basic 8,800 transport 2,500 → exempt 2,200.00.

**Overtime limits** — 13h total (5h day + 8h night) → total_pay 2,150.00, daily limit exceeded, weekly limit exceeded, 2 warnings.

**Worksheet stale-month** — `period_start=2000-01-01` rejected with "too old"; future month rejected with "future month".

## PostgreSQL / Alembic proof

- Disposable PostgreSQL 16 cluster on port 55432, database `pilot_pg_test`, Alembic `upgrade head` works.
- `tests/test_pg_spreadsheet_inputs.py` (16 tests) pass on PG — including the previously failing stale-month test.
- `tests/test_pg_worksheet_journey.py` and `tests/test_pg_monthly_journey.py` pass on PG — worksheet → frozen review → approval → PDF → bank CSV agree.
- Rounding fixes verified on SQLite golden tests; PG-specific money test not separately run for rounding (SQLite is not proof for schema/money guarantees per AGENTS.md; PG spreadsheet journey covers the worksheet/approval path on PG).

## What is NOT verified (limitations)

- No production database access; no live money proof against real Ethiopian payroll data.
- No legal certification of PAYE/pension rules; golden values are independent hand calculations, not authoritative rulings.
- Per diem, home-to-work transport, and hardship caps are unreviewed or partially reviewed.

## Cross-references

- `docs/pilot/release-blockers.md` — P1-01 (two engines), P2-01 (PG money proof)
- `docs/pilot/test-results.md` — exact test summary lines
- `docs/pilot/deferred-backlog.md` — engine unification (PLAN Next item 5)
