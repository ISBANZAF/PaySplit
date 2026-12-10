
"""add destination bank verification

Revision ID: ecccc250ae67
Revises:
Create Date: 2026-12-09 22:17:34.240359
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "ecccc250ae67"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Preserve didit_webhook_events.
    # It is intentionally managed outside Base.metadata.

    with op.batch_alter_table("destinations", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("bank_code", sa.String(length=20), nullable=True)
        )

        batch_op.add_column(
            sa.Column(
                "verified_account_name",
                sa.String(length=150),
                nullable=True,
            )
        )

        batch_op.add_column(
            sa.Column(
                "account_verified",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )

        batch_op.add_column(
            sa.Column(
                "account_verified_at",
                sa.DateTime(timezone=True),
                nullable=True,
            )
        )

        batch_op.alter_column(
            "account_number",
            existing_type=sa.VARCHAR(length=50),
            type_=sa.String(length=255),
            existing_nullable=True,
        )


def downgrade() -> None:
    with op.batch_alter_table("destinations", schema=None) as batch_op:
        batch_op.drop_column("account_verified_at")
        batch_op.drop_column("account_verified")
        batch_op.drop_column("verified_account_name")
        batch_op.drop_column("bank_code")

        batch_op.alter_column(
            "account_number",
            existing_type=sa.String(length=255),
            type_=sa.VARCHAR(length=50),
            existing_nullable=True,
        )
