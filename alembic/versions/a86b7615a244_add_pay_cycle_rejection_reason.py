
"""add pay cycle rejection reason

Revision ID: a86b7615a244
Revises: 409528bffed3
Create Date: 2026-12-10 02:02:16.401166
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "a86b7615a244"
down_revision: Union[str, Sequence[str], None] = "409528bffed3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    existing = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns("pay_cycles")
    }

    if "rejection_reason" not in existing:
        op.add_column(
            "pay_cycles",
            sa.Column(
                "rejection_reason",
                sa.String(length=255),
                nullable=True,
            ),
        )


def downgrade() -> None:
    pass
