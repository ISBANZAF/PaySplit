
"""add transfer tracking fields

Revision ID: 973079b1f4a1
Revises: ecccc250ae67
Create Date: 2026-12-09 23:27:01.120822
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "973079b1f4a1"
down_revision: Union[str, Sequence[str], None] = "ecccc250ae67"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    existing = {
        column["name"]
        for column in sa.inspect(bind).get_columns("transactions")
    }

    columns = [
        ("provider_status", sa.String(length=50)),
        ("provider_message", sa.String(length=500)),
        ("initiated_at", sa.DateTime(timezone=True)),
        ("settled_at", sa.DateTime(timezone=True)),
        ("failed_at", sa.DateTime(timezone=True)),
    ]

    for name, column_type in columns:
        if name not in existing:
            op.add_column(
                "transactions",
                sa.Column(name, column_type, nullable=True),
            )


def downgrade() -> None:
    pass
