"""Add user.session_version to invalidate sessions after password changes."""

import sqlalchemy as sa
from alembic import op

revision = 'n20261222a02'
down_revision = 'm20261214a01'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('user') as batch_op:
        batch_op.add_column(
            sa.Column(
                'session_version',
                sa.Integer(),
                nullable=False,
                server_default='0',
            )
        )


def downgrade():
    with op.batch_alter_table('user') as batch_op:
        batch_op.drop_column('session_version')
