"""
Seed the initial 2025 tax rule into the database.

Run this once after creating the TaxRule table:
    python seed_tax_rules.py

Or with Flask CLI:
    flask seed-tax-rules
"""

# The canonical values live in payroll_engine.tax_rules_seed; re-exported here
# so ``from seed_tax_rules import RULES_2025`` keeps working.
from payroll_engine.tax_rules_seed import RULES_2025 as RULES_2025
from payroll_engine.tax_rules_seed import seed_tax_rules


def seed():
    from payroll_engine import create_app

    app = create_app()
    with app.app_context():
        rule, created = seed_tax_rules()
        if not created:
            print("Tax rule '2025-v1' already exists. Skipping.")
            return rule

        print(f'Seeded tax rule: {rule.version_name} (effective {rule.effective_date})')
        print(f'  Brackets: {len(rule.brackets)}')
        print(f'  Personal relief: ETB {rule.personal_relief}')
        print(f'  Pension: employee {rule.pension_employee_rate * 100}%, employer {rule.pension_employer_rate * 100}%')
        print(f'  Expat exempt: {rule.expat_pension_exempt}')
        ot = rule.overtime_rates
        if ot:
            print(
                f'  Overtime: day={ot.get("day", "?")}x, night={ot.get("night", "?")}x, holiday={ot.get("holiday", "?")}x'
            )
        lv = rule.leave_rules
        if lv:
            print(
                f'  Leave: annual={lv.get("annual_base", "?")}d, sick={lv.get("sick_max_days", "?")}d, maternity={lv.get("maternity_days", "?")}d'
            )
        print(f'  Severance cap: {rule.severance_max_months} months')
        return rule


if __name__ == '__main__':
    seed()
