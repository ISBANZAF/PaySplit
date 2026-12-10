
"""add reversed transfer tracking

Revision ID: 409528bffed3
Revises: 973079b1f4a1
Create Date: 2026-12-10 00:41:23.385386
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "409528bffed3"
down_revision: Union[str, Sequence[str], None] = "973079b1f4a1"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    existing = {
        column["name"]
        for column in sa.inspect(op.get_bind()).get_columns("transactions")
    }

    if "reversed_at" not in existing:
        op.add_column(
            "transactions",
            sa.Column(
                "reversed_at",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
        )


def downgrade() -> None:
    pass
