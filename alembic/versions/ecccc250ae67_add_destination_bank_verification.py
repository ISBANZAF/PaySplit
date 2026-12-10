
"""bootstrap application schema and add destination bank verification

Revision ID: ecccc250ae67
Revises:
Create Date: 2026-12-09 22:17:34.240359
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

from app.database.base import Base
from app.database import models  # noqa: F401


revision: str = "ecccc250ae67"
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()

    # Create missing application tables and indexes.
    # Existing tables are not dropped or modified by create_all().
    # didit_webhook_events is not part of Base.metadata and is preserved.
    Base.metadata.create_all(bind=bind)

    # Ensure destination verification columns exist.
    inspector = sa.inspect(bind)
    existing_columns = {
        column["name"]
        for column in inspector.get_columns("destinations")
    }

    if "bank_code" not in existing_columns:
        op.add_column(
            "destinations",
            sa.Column("bank_code", sa.String(length=20), nullable=True),
        )

    if "verified_account_name" not in existing_columns:
        op.add_column(
            "destinations",
            sa.Column(
                "verified_account_name",
                sa.String(length=150),
                nullable=True,
            ),
        )

    if "account_verified" not in existing_columns:
        op.add_column(
            "destinations",
            sa.Column(
                "account_verified",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            ),
        )

    if "account_verified_at" not in existing_columns:
        op.add_column(
            "destinations",
            sa.Column(
                "account_verified_at",
                sa.DateTime(timezone=True),
                nullable=True,
            ),
        )

    # Expand account_number only if it still has the old length.
    account_number = next(
        (
            column
            for column in inspector.get_columns("destinations")
            if column["name"] == "account_number"
        ),
        None,
    )

    if account_number and getattr(account_number["type"], "length", None) == 50:
        op.alter_column(
            "destinations",
            "account_number",
            existing_type=sa.String(length=50),
            type_=sa.String(length=255),
            existing_nullable=True,
        )


def downgrade() -> None:
    # Intentionally do not drop the bootstrapped application schema.
    # This migration is the database baseline.
    pass
