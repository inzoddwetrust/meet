"""base

The base of the migrations: no table. It gives a database migrated by meet a
revision to stand at, which ``/health`` reads (``db``) and compares with the
head of the code (``schema``); the first table revises it.

Revision ID: 0001
Revises:
Create Date: 2026-11-26
"""

from collections.abc import Sequence

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
