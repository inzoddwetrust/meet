"""the open meetings by their term

The closing of terms (DM-215) looks for open meetings whose term has come,
``closed_at IS NULL AND closes_at <= now()``, every pass: a partial index on
``closes_at`` of the open meetings keeps that a range read, not a read of the
whole table.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_index(
        "meetings_open_closes_at_idx",
        "meetings",
        ["closes_at"],
        postgresql_where=sa.text("closed_at IS NULL"),
    )


def downgrade() -> None:
    op.drop_index("meetings_open_closes_at_idx", table_name="meetings")
