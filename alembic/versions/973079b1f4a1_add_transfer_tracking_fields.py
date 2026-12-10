
"""add transfer tracking fields

Revision ID: 973079b1f4a1
Revises: ecccc250ae67
Create Date: 2026-12-09 23:27:01.120822
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "973079b1f4a1"
down_revision: Union[str, Sequence[str], None] = "ecccc250ae67"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add transfer tracking fields."""

    with op.batch_alter_table("transactions", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("provider_status", sa.String(length=50), nullable=True)
        )
        batch_op.add_column(
            sa.Column("provider_message", sa.String(length=500), nullable=True)
        )
        batch_op.add_column(
            sa.Column("initiated_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("settled_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.add_column(
            sa.Column("failed_at", sa.DateTime(timezone=True), nullable=True)
        )


def downgrade() -> None:
    """Remove transfer tracking fields."""

    with op.batch_alter_table("transactions", schema=None) as batch_op:
        batch_op.drop_column("failed_at")
        batch_op.drop_column("settled_at")
        batch_op.drop_column("initiated_at")
        batch_op.drop_column("provider_message")
        batch_op.drop_column("provider_status")
