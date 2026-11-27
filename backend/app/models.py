"""Tables of the backend: meetings, their rooms, participants and events.

Every row carries the consumer it belongs to, and every reference between
tables carries it too: a room, a participant or an event refers to its
meeting by ``(consumer_id, meeting_id)``, so no row can point at a meeting
of another consumer (par0 3 item 8). An event refers to its room and its
participant within its own meeting, ``(meeting_id, room_id)`` and
``(meeting_id, participant_id)``.

There is no table of consumers: a consumer is the id of the consumer keys
file (``app.consumers``). There is no name of a person anywhere: a
participant is the consumer's opaque id (par0 3 item 5).
"""

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    PrimaryKeyConstraint,
    Table,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.types import UserDefinedType


class Base(DeclarativeBase):
    """Base of every ORM model; its metadata is the target of migrations."""


class Xid8(UserDefinedType[str]):
    """Postgres ``xid8``: the id of the transaction that wrote a row."""

    cache_ok = True

    def get_col_spec(self, **kw: object) -> str:
        return "xid8"


ROLES = ("host", "participant")
CLOSED_BY = ("host", "term", "consumer")
EVENT_KINDS = ("entered", "left", "closed")


def _one_of(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


meetings = Table(
    "meetings",
    Base.metadata,
    Column("id", Uuid, server_default=text("gen_random_uuid()"), nullable=False),
    Column("consumer_id", Text, nullable=False),
    Column("creation_key", Text, nullable=True),
    Column("max_participants", Integer, nullable=False),
    Column("wait_for_host", Boolean, server_default=text("true"), nullable=False),
    Column("host_entry_from", DateTime(timezone=True), nullable=True),
    Column("participant_entry_from", DateTime(timezone=True), nullable=True),
    Column("closes_at", DateTime(timezone=True), nullable=False),
    Column(
        "created_at", DateTime(timezone=True), server_default=func.now(), nullable=False
    ),
    Column("closed_at", DateTime(timezone=True), nullable=True),
    Column("closed_by", Text, nullable=True),
    PrimaryKeyConstraint("id", name="meetings_pkey"),
    UniqueConstraint("consumer_id", "id", name="meetings_consumer_id_id_key"),
    CheckConstraint("max_participants > 0", name="meetings_max_participants_check"),
    CheckConstraint(
        "char_length(consumer_id) BETWEEN 1 AND 63", name="meetings_consumer_id_check"
    ),
    CheckConstraint(
        "char_length(creation_key) BETWEEN 1 AND 128",
        name="meetings_creation_key_check",
    ),
    CheckConstraint(
        f"(closed_at IS NULL AND closed_by IS NULL) OR"
        f" (closed_at IS NOT NULL AND closed_by IS NOT NULL"
        f" AND {_one_of('closed_by', CLOSED_BY)})",
        name="meetings_closed_check",
    ),
    # The closing of terms reads the open meetings by their term (DM-215).
    Index(
        "meetings_open_closes_at_idx",
        "closes_at",
        postgresql_where=text("closed_at IS NULL"),
    ),
    Index(
        "meetings_consumer_id_creation_key_key",
        "consumer_id",
        "creation_key",
        unique=True,
        postgresql_where=text("creation_key IS NOT NULL"),
    ),
)

participants = Table(
    "participants",
    Base.metadata,
    Column("consumer_id", Text, nullable=False),
    Column("meeting_id", Uuid, nullable=False),
    Column("participant_id", Text, nullable=False),
    Column("role", Text, nullable=False),
    PrimaryKeyConstraint("meeting_id", "participant_id", name="participants_pkey"),
    ForeignKeyConstraint(
        ["consumer_id", "meeting_id"],
        ["meetings.consumer_id", "meetings.id"],
        name="participants_meeting_fkey",
    ),
    CheckConstraint(
        "char_length(participant_id) BETWEEN 1 AND 128",
        name="participants_participant_id_check",
    ),
    CheckConstraint(_one_of("role", ROLES), name="participants_role_check"),
)

rooms = Table(
    "rooms",
    Base.metadata,
    Column("id", Uuid, server_default=text("gen_random_uuid()"), nullable=False),
    Column("consumer_id", Text, nullable=False),
    Column("meeting_id", Uuid, nullable=False),
    Column("is_main", Boolean, nullable=False),
    Column("host_participant_id", Text, nullable=True),
    Column(
        "created_at", DateTime(timezone=True), server_default=func.now(), nullable=False
    ),
    Column("closed_at", DateTime(timezone=True), nullable=True),
    PrimaryKeyConstraint("id", name="rooms_pkey"),
    UniqueConstraint("meeting_id", "id", name="rooms_meeting_id_id_key"),
    ForeignKeyConstraint(
        ["consumer_id", "meeting_id"],
        ["meetings.consumer_id", "meetings.id"],
        name="rooms_meeting_fkey",
    ),
    ForeignKeyConstraint(
        ["meeting_id", "host_participant_id"],
        ["participants.meeting_id", "participants.participant_id"],
        name="rooms_host_participant_fkey",
    ),
    Index(
        "rooms_one_main_per_meeting",
        "meeting_id",
        unique=True,
        postgresql_where=text("is_main"),
    ),
)

events = Table(
    "events",
    Base.metadata,
    Column("id", BigInteger, Identity(always=True), nullable=False),
    Column("tx", Xid8, server_default=text("pg_current_xact_id()"), nullable=False),
    Column("consumer_id", Text, nullable=False),
    Column("meeting_id", Uuid, nullable=False),
    Column("room_id", Uuid, nullable=True),
    Column("participant_id", Text, nullable=True),
    Column("kind", Text, nullable=False),
    Column("at", DateTime(timezone=True), nullable=False),
    Column("key", Text, nullable=True),
    Column("closed_by", Text, nullable=True),
    PrimaryKeyConstraint("id", name="events_pkey"),
    ForeignKeyConstraint(
        ["consumer_id", "meeting_id"],
        ["meetings.consumer_id", "meetings.id"],
        name="events_meeting_fkey",
    ),
    ForeignKeyConstraint(
        ["meeting_id", "room_id"],
        ["rooms.meeting_id", "rooms.id"],
        name="events_room_fkey",
    ),
    ForeignKeyConstraint(
        ["meeting_id", "participant_id"],
        ["participants.meeting_id", "participants.participant_id"],
        name="events_participant_fkey",
    ),
    UniqueConstraint("meeting_id", "key", name="events_meeting_id_key_key"),
    CheckConstraint(_one_of("kind", EVENT_KINDS), name="events_kind_check"),
    CheckConstraint("char_length(key) BETWEEN 1 AND 200", name="events_key_check"),
    # The fields each kind carries, as implications by kind: the set of kinds
    # is events_kind_check's alone, so each of the two refuses by its own name.
    CheckConstraint(
        "(kind <> 'closed' OR (room_id IS NULL AND participant_id IS NULL"
        " AND key IS NULL AND closed_by IS NOT NULL"
        f" AND {_one_of('closed_by', CLOSED_BY)}))"
        " AND (kind NOT IN ('entered', 'left') OR (room_id IS NOT NULL"
        " AND participant_id IS NOT NULL AND key IS NOT NULL AND closed_by IS NULL))",
        name="events_fields_check",
    ),
    Index(
        "events_one_closed_per_meeting",
        "meeting_id",
        unique=True,
        postgresql_where=text("kind = 'closed'"),
    ),
    # The feed reads a consumer's events by (tx, id) after its cursor (DM-177).
    Index("events_consumer_id_tx_id_idx", "consumer_id", "tx", "id"),
)
