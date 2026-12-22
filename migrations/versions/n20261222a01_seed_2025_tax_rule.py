"""Seed the baseline 2025-v1 PAYE/pension/overtime/leave TaxRule.

Data migration, no schema change. Inserts the exact 2025-v1 row only when no
row with version_name='2025-v1' exists, so a fresh database created by
``flask db upgrade`` never starts payroll without an applicable rule. Safe to
re-run (idempotent); downgrade is an intentional no-op so historical payroll
facts are not stranded without their rule.
"""

from datetime import UTC, date, datetime

import sqlalchemy as sa
from alembic import op

revision = 'n20261222a01'
down_revision = 'm20261214a01'
branch_labels = None
depends_on = None

RULES_NOTES = (
    'PAYE on gross per adviser decision 2026-10-25 '
    '(Proclamation 979/2016 Arts 10-12, as amended by 1395/2025); '
    'final licensed-accountant sign-off pending before real payroll.'
)

# Self-contained copy of the seed literal used by
# payroll_engine.tax_rules_seed.RULES_2025. A migration must not change if the
# application seed constant is edited later.
RULES_2025 = {
    'version': '2025-v1',
    'effective_date': '2025-07-07',
    'brackets': [
        {'min': 0, 'max': 2000, 'rate': 0.00},
        {'min': 2001, 'max': 4000, 'rate': 0.15},
        {'min': 4001, 'max': 7000, 'rate': 0.20},
        {'min': 7001, 'max': 10000, 'rate': 0.25},
        {'min': 10001, 'max': 14000, 'rate': 0.30},
        {'min': 14001, 'max': None, 'rate': 0.35},
    ],
    'personal_relief': 0,
    'pension': {'employee_rate': 0.07, 'employer_rate': 0.11, 'deduction_order': 'after_tax', 'expat_exemption': True},
    'overtime': {
        'rates': {'day': 1.50, 'night': 1.75, 'holiday': 2.00, 'rest_day_holiday': 2.50},
        'max_hours_month': 20,
        'max_hours_year': 100,
        'monthly_hours': 208,
        'source': 'Labor Proclamation No. 1156/2019, Article 68(1)(a)-(d)',
    },
    'leave': {
        'annual_base': 16,
        'annual_increment': 1,
        'annual_max': 30,
        'sick_max_days': 180,
        'sick_tier_1_days': 30,
        'sick_tier_2_days': 60,
        'maternity_days': 120,
        'paternity_days': 3,
        'special_days': 3,
        'source': (
            'Labor Proclamation No. 1156/2019: annual leave Art. 77(1); '
            'sick leave Art. 85-86; maternity leave Art. 88; '
            'paternity leave Art. 81(2)'
        ),
    },
    'severance': {'max_months': 12, 'source': 'Labor Proclamation No. 1156/2019, Articles 40-42'},
}

_TAX_RULE = sa.table(
    'tax_rule',
    sa.column('version_name', sa.String),
    sa.column('effective_date', sa.Date),
    sa.column('country', sa.String),
    sa.column('rules_json', sa.JSON),
    sa.column('status', sa.String),
    sa.column('created_at', sa.DateTime),
    sa.column('notes', sa.Text),
)


def upgrade():
    conn = op.get_bind()
    existing = conn.execute(
        sa.text('SELECT 1 FROM tax_rule WHERE version_name = :version_name'),
        {'version_name': '2025-v1'},
    ).first()
    if existing is not None:
        return
    conn.execute(
        _TAX_RULE.insert().values(
            version_name='2025-v1',
            effective_date=date(2025, 7, 7),
            country='ET',
            rules_json=RULES_2025,
            status='active',
            created_at=datetime.now(UTC).replace(tzinfo=None),
            notes=RULES_NOTES,
        )
    )


def downgrade():
    # Intentional no-op: payroll history keeps depending on the baseline rule.
    pass
