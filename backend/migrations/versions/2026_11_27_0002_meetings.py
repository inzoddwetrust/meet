"""meetings, rooms, participants, events

The tables of meet (TZ 5.1-5.5, 5.7). Every row carries its consumer, and
every reference to a meeting is ``(consumer_id, meeting_id)``: a row of one
consumer cannot point at a meeting of another. An event refers to its room
and participant within its own meeting.

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-27
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.models import Xid8

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

NOW = sa.text("now()")
UUID_DEFAULT = sa.text("gen_random_uuid()")


def upgrade() -> None:
    op.create_table(
        "meetings",
        sa.Column("id", sa.Uuid(), server_default=UUID_DEFAULT, nullable=False),
        sa.Column("consumer_id", sa.Text(), nullable=False),
        sa.Column("creation_key", sa.Text(), nullable=True),
        sa.Column("max_participants", sa.Integer(), nullable=False),
        sa.Column(
            "wait_for_host",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
        sa.Column("host_entry_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("participant_entry_from", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closes_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False
        ),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("closed_by", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="meetings_pkey"),
        sa.UniqueConstraint("consumer_id", "id", name="meetings_consumer_id_id_key"),
        sa.CheckConstraint(
            "max_participants > 0", name="meetings_max_participants_check"
        ),
        sa.CheckConstraint(
            "char_length(consumer_id) BETWEEN 1 AND 63",
            name="meetings_consumer_id_check",
        ),
        sa.CheckConstraint(
            "char_length(creation_key) BETWEEN 1 AND 128",
            name="meetings_creation_key_check",
        ),
        sa.CheckConstraint(
            "(closed_at IS NULL AND closed_by IS NULL) OR (closed_at IS NOT NULL"
            " AND closed_by IS NOT NULL AND closed_by IN ('host', 'term', 'consumer'))",
            name="meetings_closed_check",
        ),
    )
    op.create_index(
        "meetings_consumer_id_creation_key_key",
        "meetings",
        ["consumer_id", "creation_key"],
        unique=True,
        postgresql_where=sa.text("creation_key IS NOT NULL"),
    )
    op.create_table(
        "participants",
        sa.Column("consumer_id", sa.Text(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("participant_id", sa.Text(), nullable=False),
        sa.Column("role", sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint(
            "meeting_id", "participant_id", name="participants_pkey"
        ),
        sa.ForeignKeyConstraint(
            ["consumer_id", "meeting_id"],
            ["meetings.consumer_id", "meetings.id"],
            name="participants_meeting_fkey",
        ),
        sa.CheckConstraint(
            "char_length(participant_id) BETWEEN 1 AND 128",
            name="participants_participant_id_check",
        ),
        sa.CheckConstraint(
            "role IN ('host', 'participant')", name="participants_role_check"
        ),
    )
    op.create_table(
        "rooms",
        sa.Column("id", sa.Uuid(), server_default=UUID_DEFAULT, nullable=False),
        sa.Column("consumer_id", sa.Text(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("is_main", sa.Boolean(), nullable=False),
        sa.Column("host_participant_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=NOW, nullable=False
        ),
        sa.Column("closed_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="rooms_pkey"),
        sa.UniqueConstraint("meeting_id", "id", name="rooms_meeting_id_id_key"),
        sa.ForeignKeyConstraint(
            ["consumer_id", "meeting_id"],
            ["meetings.consumer_id", "meetings.id"],
            name="rooms_meeting_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id", "host_participant_id"],
            ["participants.meeting_id", "participants.participant_id"],
            name="rooms_host_participant_fkey",
        ),
    )
    op.create_index(
        "rooms_one_main_per_meeting",
        "rooms",
        ["meeting_id"],
        unique=True,
        postgresql_where=sa.text("is_main"),
    )
    op.create_table(
        "events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=True), nullable=False),
        sa.Column(
            "tx", Xid8(), server_default=sa.text("pg_current_xact_id()"), nullable=False
        ),
        sa.Column("consumer_id", sa.Text(), nullable=False),
        sa.Column("meeting_id", sa.Uuid(), nullable=False),
        sa.Column("room_id", sa.Uuid(), nullable=True),
        sa.Column("participant_id", sa.Text(), nullable=True),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("key", sa.Text(), nullable=True),
        sa.Column("closed_by", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name="events_pkey"),
        sa.ForeignKeyConstraint(
            ["consumer_id", "meeting_id"],
            ["meetings.consumer_id", "meetings.id"],
            name="events_meeting_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id", "room_id"],
            ["rooms.meeting_id", "rooms.id"],
            name="events_room_fkey",
        ),
        sa.ForeignKeyConstraint(
            ["meeting_id", "participant_id"],
            ["participants.meeting_id", "participants.participant_id"],
            name="events_participant_fkey",
        ),
        sa.UniqueConstraint("meeting_id", "key", name="events_meeting_id_key_key"),
        sa.CheckConstraint(
            "kind IN ('entered', 'left', 'closed')", name="events_kind_check"
        ),
        sa.CheckConstraint(
            "char_length(key) BETWEEN 1 AND 200", name="events_key_check"
        ),
        # Implications by kind: the set of kinds is events_kind_check's alone,
        # so each of the two refuses by its own name.
        sa.CheckConstraint(
            "(kind <> 'closed' OR (room_id IS NULL AND participant_id IS NULL"
            " AND key IS NULL AND closed_by IS NOT NULL"
            " AND closed_by IN ('host', 'term', 'consumer')))"
            " AND (kind NOT IN ('entered', 'left') OR (room_id IS NOT NULL"
            " AND participant_id IS NOT NULL AND key IS NOT NULL"
            " AND closed_by IS NULL))",
            name="events_fields_check",
        ),
    )
    op.create_index(
        "events_one_closed_per_meeting",
        "events",
        ["meeting_id"],
        unique=True,
        postgresql_where=sa.text("kind = 'closed'"),
    )
    op.create_index(
        "events_consumer_id_tx_id_idx", "events", ["consumer_id", "tx", "id"]
    )


def downgrade() -> None:
    op.drop_table("events")
    op.drop_table("rooms")
    op.drop_table("participants")
    op.drop_table("meetings")
