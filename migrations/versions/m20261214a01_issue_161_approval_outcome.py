"""Issue #161: approval outcome tracking and opt-in salary notifications.

- company.salary_notifications_enabled: employee salary WhatsApps are OFF for
  the pilot unless a company explicitly turns them on.
- payroll_run.pdf_batch_id / pdf_pending: one RQ batch for the whole run and a
  visible "Payslips pending, retry" state when Redis is unavailable.
"""

import sqlalchemy as sa
from alembic import op

revision = 'm20261214a01'
down_revision = 'l20261119a02'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('company') as batch_op:
        batch_op.add_column(
            sa.Column(
                'salary_notifications_enabled',
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )

    with op.batch_alter_table('payroll_run') as batch_op:
        batch_op.add_column(sa.Column('pdf_batch_id', sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column(
                'pdf_pending',
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )


def downgrade():
    with op.batch_alter_table('payroll_run') as batch_op:
        batch_op.drop_column('pdf_pending')
        batch_op.drop_column('pdf_batch_id')

    with op.batch_alter_table('company') as batch_op:
        batch_op.drop_column('salary_notifications_enabled')
