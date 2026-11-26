"""The data of meet, read and written for one consumer at a time.

Every function takes the consumer the request is known to come from (the id
``app.consumers`` resolved its key to) and filters by it in the query itself
(par0 3 item 8): a meeting, room, participant or event of another consumer is
never read, never written, never referred to. A meeting another consumer owns
answers as one that does not exist -- ``None`` -- and tells nothing about it.

Locks: a path that writes in the light of a meeting's state takes the
meeting's row first (``FOR NO KEY UPDATE``) and the rows under it after --
``close_meeting`` (meeting, then its rooms), ``add_room`` (meeting, then the
new room). No path holds a room or a participant and then waits for a
meeting. ``record_event`` and ``ensure_participant`` lock no meeting: their
foreign keys take ``KEY SHARE``, which ``NO KEY UPDATE`` does not block.
"""

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import DateTime, Text, Uuid, and_, literal, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.models import events, meetings, participants, rooms

Role = Literal["host", "participant"]
ClosedBy = Literal["host", "term", "consumer"]
Movement = Literal["entered", "left"]


class MeetingClosed(Exception):  # noqa: N818 -- named at the gate of DM-174
    """The meeting is closed: it takes no new room."""


class CreationKeyReused(Exception):  # noqa: N818 -- named at the gate of DM-174
    """A creation key the consumer used before, with other parameters."""


class RoleMismatch(Exception):  # noqa: N818 -- named at the gate of DM-174
    """A participant of the meeting comes again with another role."""


@dataclass(frozen=True)
class MeetingParams:
    """The parameters of a meeting, from the consumer's request (TZ 5.3).

    ``max_participants`` and ``closes_at`` have no default: only the consumer
    knows how many and when (owner's decision R-13; the gate's answer of DM-174,
    item 4).
    """

    max_participants: int
    closes_at: datetime
    wait_for_host: bool = True
    host_entry_from: datetime | None = None
    participant_entry_from: datetime | None = None

    def __post_init__(self) -> None:
        for name in ("closes_at", "host_entry_from", "participant_entry_from"):
            value = getattr(self, name)
            if value is not None and value.utcoffset() is None:
                raise ValueError(f"{name} has no time zone")


@dataclass(frozen=True)
class Meeting:
    id: UUID
    params: MeetingParams
    created_at: datetime
    closed_at: datetime | None
    closed_by: str | None
    main_room_id: UUID


@dataclass(frozen=True)
class Event:
    id: int
    meeting_id: UUID
    room_id: UUID | None
    participant_id: str | None
    kind: str
    at: datetime
    key: str | None
    closed_by: str | None


PARAMS = (
    "max_participants",
    "closes_at",
    "wait_for_host",
    "host_entry_from",
    "participant_entry_from",
)


def _params(row: Row[tuple[object, ...]]) -> MeetingParams:
    m = row._mapping
    return MeetingParams(**{name: m[name] for name in PARAMS})


async def _meeting(
    conn: AsyncConnection, consumer: str, meeting_id: UUID
) -> Meeting | None:
    row = (
        await conn.execute(
            select(meetings, rooms.c.id.label("main_room_id"))
            .join(
                rooms,
                and_(
                    rooms.c.meeting_id == meetings.c.id,
                    rooms.c.consumer_id == meetings.c.consumer_id,
                    rooms.c.is_main,
                ),
            )
            .where(meetings.c.id == meeting_id, meetings.c.consumer_id == consumer)
        )
    ).first()
    if row is None:
        return None
    m = row._mapping
    return Meeting(
        id=m["id"],
        params=_params(row),
        created_at=m["created_at"],
        closed_at=m["closed_at"],
        closed_by=m["closed_by"],
        main_room_id=m["main_room_id"],
    )


async def create_meeting(
    engine: AsyncEngine,
    consumer: str,
    params: MeetingParams,
    creation_key: str | None = None,
) -> Meeting:
    """A new meeting of ``consumer`` with its main room.

    With ``creation_key``, a repeat returns the meeting the key created, and
    makes no second one; the key with other parameters is
    ``CreationKeyReused``. Keys are the consumer's own: another consumer's
    equal key is another meeting.
    """
    values = {"consumer_id": consumer, "creation_key": creation_key}
    values.update({name: getattr(params, name) for name in PARAMS})
    async with engine.begin() as conn:
        statement = insert(meetings).values(**values)
        if creation_key is not None:
            statement = statement.on_conflict_do_nothing(
                index_elements=["consumer_id", "creation_key"],
                index_where=meetings.c.creation_key.is_not(None),
            )
        created = (
            await conn.execute(statement.returning(meetings.c.id))
        ).scalar_one_or_none()
        if created is not None:
            await conn.execute(
                insert(rooms).values(
                    consumer_id=consumer, meeting_id=created, is_main=True
                )
            )
            meeting = await _meeting(conn, consumer, created)
        else:
            existing = (
                await conn.execute(
                    select(meetings.c.id).where(
                        meetings.c.consumer_id == consumer,
                        meetings.c.creation_key == creation_key,
                    )
                )
            ).scalar_one()
            meeting = await _meeting(conn, consumer, existing)
            if meeting is not None and meeting.params != params:
                raise CreationKeyReused(
                    "the creation key made a meeting with other parameters"
                )
    if meeting is None:
        raise RuntimeError("a meeting just written cannot be read back")
    return meeting


async def get_meeting(
    engine: AsyncEngine, consumer: str, meeting_id: UUID
) -> Meeting | None:
    """The meeting, if it is ``consumer``'s."""
    async with engine.connect() as conn:
        return await _meeting(conn, consumer, meeting_id)


async def add_room(engine: AsyncEngine, consumer: str, meeting_id: UUID) -> UUID | None:
    """A new child room of the meeting; ``None`` if the meeting is not
    ``consumer``'s; ``MeetingClosed`` if it is closed, and no room."""
    async with engine.begin() as conn:
        found = (
            await conn.execute(
                select(meetings.c.closed_at)
                .where(meetings.c.id == meeting_id, meetings.c.consumer_id == consumer)
                .with_for_update(key_share=True)
            )
        ).first()
        if found is None:
            return None
        if found.closed_at is not None:
            raise MeetingClosed("the meeting is closed")
        room: UUID = (
            await conn.execute(
                insert(rooms)
                .values(consumer_id=consumer, meeting_id=meeting_id, is_main=False)
                .returning(rooms.c.id)
            )
        ).scalar_one()
    return room


async def ensure_participant(
    engine: AsyncEngine,
    consumer: str,
    meeting_id: UUID,
    participant_id: str,
    role: Role,
) -> bool | None:
    """The participant of the meeting, written once: ``True`` when written
    now, ``False`` when it was there with the same role, ``None`` if the
    meeting is not ``consumer``'s; another role is ``RoleMismatch``."""
    async with engine.begin() as conn:
        source = select(
            meetings.c.consumer_id,
            meetings.c.id,
            literal(participant_id, Text),
            literal(role, Text),
        ).where(meetings.c.id == meeting_id, meetings.c.consumer_id == consumer)
        written = (
            await conn.execute(
                insert(participants)
                .from_select(
                    ["consumer_id", "meeting_id", "participant_id", "role"], source
                )
                .on_conflict_do_nothing(index_elements=["meeting_id", "participant_id"])
                .returning(participants.c.role)
            )
        ).first()
        if written is not None:
            return True
        there = (
            await conn.execute(
                select(participants.c.role).where(
                    participants.c.consumer_id == consumer,
                    participants.c.meeting_id == meeting_id,
                    participants.c.participant_id == participant_id,
                )
            )
        ).scalar_one_or_none()
    if there is None:
        return None
    if there != role:
        raise RoleMismatch("the participant has another role in this meeting")
    return False


async def record_event(
    engine: AsyncEngine,
    consumer: str,
    meeting_id: UUID,
    kind: Movement,
    room_id: UUID,
    participant_id: str,
    at: datetime,
    key: str,
) -> int | None:
    """The event, written once per ``key`` of the meeting: a repeat --
    one after the other or at once -- returns the id of the first and writes
    no second row. ``None`` if the meeting is not ``consumer``'s.

    Events of a closed meeting are written: leaving after the end is a fact.
    """
    async with engine.begin() as conn:
        source = select(
            meetings.c.consumer_id,
            meetings.c.id,
            literal(room_id, Uuid),
            literal(participant_id, Text),
            literal(kind, Text),
            literal(at, DateTime(timezone=True)),
            literal(key, Text),
        ).where(meetings.c.id == meeting_id, meetings.c.consumer_id == consumer)
        columns = ["consumer_id", "meeting_id", "room_id", "participant_id"]
        columns += ["kind", "at", "key"]
        written = (
            await conn.execute(
                insert(events)
                .from_select(columns, source)
                .on_conflict_do_nothing(index_elements=["meeting_id", "key"])
                .returning(events.c.id)
            )
        ).scalar_one_or_none()
        if written is not None:
            return int(written)
        there = (
            await conn.execute(
                select(events.c.id).where(
                    events.c.consumer_id == consumer,
                    events.c.meeting_id == meeting_id,
                    events.c.key == key,
                )
            )
        ).scalar_one_or_none()
    return None if there is None else int(there)


async def close_meeting(
    engine: AsyncEngine,
    consumer: str,
    meeting_id: UUID,
    by: ClosedBy,
    at: datetime,
) -> Meeting | None:
    """The meeting closed: ``closed_at`` and ``closed_by``, its open rooms
    closed, one ``closed`` event. A second close changes nothing and returns
    the meeting as the first one left it. ``None`` if the meeting is not
    ``consumer``'s."""
    async with engine.begin() as conn:
        found = (
            await conn.execute(
                select(meetings.c.closed_at)
                .where(meetings.c.id == meeting_id, meetings.c.consumer_id == consumer)
                .with_for_update(key_share=True)
            )
        ).first()
        if found is None:
            return None
        if found.closed_at is None:
            await conn.execute(
                update(meetings)
                .where(meetings.c.id == meeting_id, meetings.c.consumer_id == consumer)
                .values(closed_at=at, closed_by=by)
            )
            await conn.execute(
                update(rooms)
                .where(
                    rooms.c.meeting_id == meeting_id,
                    rooms.c.consumer_id == consumer,
                    rooms.c.closed_at.is_(None),
                )
                .values(closed_at=at)
            )
            await conn.execute(
                insert(events).values(
                    consumer_id=consumer,
                    meeting_id=meeting_id,
                    kind="closed",
                    at=at,
                    closed_by=by,
                )
            )
        return await _meeting(conn, consumer, meeting_id)


async def meeting_events(
    engine: AsyncEngine, consumer: str, meeting_id: UUID
) -> list[Event]:
    """The events of the meeting, oldest first; none if it is not
    ``consumer``'s."""
    async with engine.connect() as conn:
        result = await conn.execute(
            select(
                events.c.id,
                events.c.meeting_id,
                events.c.room_id,
                events.c.participant_id,
                events.c.kind,
                events.c.at,
                events.c.key,
                events.c.closed_by,
            )
            .where(events.c.consumer_id == consumer, events.c.meeting_id == meeting_id)
            .order_by(events.c.id)
        )
        return [Event(**row._mapping) for row in result]
