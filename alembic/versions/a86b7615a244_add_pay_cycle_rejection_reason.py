
"""add pay cycle rejection reason

Revision ID: a86b7615a244
Revises: 409528bffed3
Create Date: 2026-12-10 02:02:16.401166
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "a86b7615a244"
down_revision: Union[str, Sequence[str], None] = "409528bffed3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table("pay_cycles", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column(
                "rejection_reason",
                sa.String(length=255),
                nullable=True,
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("pay_cycles", schema=None) as batch_op:
        batch_op.drop_column("rejection_reason")
