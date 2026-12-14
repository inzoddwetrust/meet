"""The data of meet, read and written for one consumer at a time.

Every function takes the consumer the request is known to come from (the id
``app.consumers`` resolved its key to) and filters by it in the query itself
(par0 3 item 8): a meeting, room, participant or event of another consumer is
never read, never written, never referred to. A meeting another consumer owns
answers as one that does not exist -- ``None`` -- and tells nothing about it.

Locks: a path that writes in the light of a meeting's state takes the
meeting's row first (``FOR NO KEY UPDATE``) and the rows under it after --
``close_meeting`` (meeting, then its rooms), ``add_room`` (meeting, then the
new room), ``update_meeting`` (meeting only). No path holds a room or a
participant and then waits for a meeting. ``record_event`` and
``ensure_participant`` lock no meeting: their foreign keys take ``KEY SHARE``,
which ``NO KEY UPDATE`` does not block.

A meeting whose term has come is closed when it is touched (the gate's answer
of DM-175, item 12): ``get_meeting``, ``update_meeting`` and ``close_meeting``,
finding ``closes_at <= now()`` on an open meeting, first close it -- by
``term``, at ``closes_at``, the time of the fact -- in their own transaction,
and then answer about the closed meeting. No answer depends on whether the
closing of terms (DM-215) has come by yet.
"""

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import UUID

from sqlalchemy import DateTime, Text, Uuid, and_, func, literal, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Row
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.models import events, meetings, participants, rooms

logger = logging.getLogger(__name__)

# The closing of terms (DM-215): a pass at start, then one every
# TERM_INTERVAL_S; a meeting nobody touches is closed at most
# TERM_DELAY_BOUND_S after its term -- the interval and a pass, with room.
TERM_INTERVAL_S = 15.0
TERM_DELAY_BOUND_S = 30.0
TERM_BATCH = 100

Role = Literal["host", "participant"]
ClosedBy = Literal["host", "term", "consumer"]
Movement = Literal["entered", "left"]


class MeetingClosed(Exception):  # noqa: N818 -- named at the gate of DM-174
    """The meeting is closed: it takes no new room and no change. Carries the
    facts of the closing, ``closed_at`` and ``closed_by`` (API v1 2)."""

    def __init__(self, closed_at: datetime, closed_by: str) -> None:
        super().__init__("the meeting is closed")
        self.closed_at = closed_at
        self.closed_by = closed_by


class CreationKeyReused(Exception):  # noqa: N818 -- named at the gate of DM-174
    """A creation key the consumer used before, with other parameters."""


class RoleMismatch(Exception):  # noqa: N818 -- named at the gate of DM-174
    """A participant of the meeting comes again with another role; ``role``
    is the one it has (API v1 2)."""

    def __init__(self, role: str) -> None:
        super().__init__("the participant has another role in this meeting")
        self.role = role


class TooEarly(Exception):  # noqa: N818 -- the API's code, too_early
    """Entry for this role is not open yet; ``opens_at`` -- when it opens."""

    def __init__(self, opens_at: datetime) -> None:
        super().__init__("entry for this role is not open yet")
        self.opens_at = opens_at


class Full(Exception):  # noqa: N818 -- the API's code, full
    """The participants inside reach the meeting's limit."""

    def __init__(self, max_participants: int) -> None:
        super().__init__("the meeting is full")
        self.max_participants = max_participants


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
) -> tuple[Meeting, bool]:
    """A new meeting of ``consumer`` with its main room, and ``True``.

    With ``creation_key``, a repeat returns the meeting the key created and
    ``False``, and makes no second one; the key with other parameters is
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
    return meeting, created is not None


async def _close(
    conn: AsyncConnection, consumer: str, meeting_id: UUID, by: str, at: datetime
) -> None:
    """Close the open meeting whose row ``conn`` holds: the meeting, its open
    rooms, one ``closed`` event."""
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


async def _lock(
    conn: AsyncConnection, consumer: str, meeting_id: UUID, *, settle: bool
) -> Row[tuple[object, ...]] | None:
    """Lock the meeting's row -- first, as every path does -- and, with
    ``settle``, close it by term at ``closes_at`` if its term has come and it
    is open. The row as it stands after: ``closed_at``, ``closed_by``."""
    statement = (
        select(
            meetings.c.closed_at,
            meetings.c.closed_by,
            meetings.c.closes_at,
            (meetings.c.closes_at <= func.now()).label("due"),
        )
        .where(meetings.c.id == meeting_id, meetings.c.consumer_id == consumer)
        .with_for_update(key_share=True)
    )
    found = (await conn.execute(statement)).first()
    if found is None or found.closed_at is not None or not settle or not found.due:
        return found
    await _close(conn, consumer, meeting_id, "term", found.closes_at)
    return (await conn.execute(statement)).first()


async def get_meeting(
    engine: AsyncEngine, consumer: str, meeting_id: UUID
) -> Meeting | None:
    """The meeting, if it is ``consumer``'s; one whose term has come is
    closed by term first."""
    async with engine.begin() as conn:
        due = (
            await conn.execute(
                select(
                    and_(
                        meetings.c.closed_at.is_(None),
                        meetings.c.closes_at <= func.now(),
                    )
                ).where(meetings.c.id == meeting_id, meetings.c.consumer_id == consumer)
            )
        ).scalar_one_or_none()
        if due:
            await _lock(conn, consumer, meeting_id, settle=True)
        return await _meeting(conn, consumer, meeting_id)


async def update_meeting(
    engine: AsyncEngine,
    consumer: str,
    meeting_id: UUID,
    changes: Mapping[str, object],
) -> Meeting | None:
    """The meeting with ``changes`` -- any of its parameters -- made; ``None``
    if the meeting is not ``consumer``'s. A closed meeting is not changed:
    ``MeetingClosed`` with its facts; one whose term has come is closed by term
    first, and is closed."""
    unknown = set(changes) - set(PARAMS)
    if unknown:
        raise ValueError(f"not parameters of a meeting: {sorted(unknown)}")
    refused: MeetingClosed | None = None
    meeting: Meeting | None = None
    async with engine.begin() as conn:
        found = await _lock(conn, consumer, meeting_id, settle=True)
        if found is None:
            return None
        if found.closed_at is not None:
            refused = MeetingClosed(found.closed_at, str(found.closed_by))
        else:
            if changes:
                await conn.execute(
                    update(meetings)
                    .where(
                        meetings.c.id == meeting_id, meetings.c.consumer_id == consumer
                    )
                    .values(**changes)
                )
            meeting = await _meeting(conn, consumer, meeting_id)
    if refused is not None:
        raise refused
    if meeting is None:
        raise RuntimeError("a meeting just changed cannot be read back")
    return meeting


async def add_room(
    engine: AsyncEngine,
    consumer: str,
    meeting_id: UUID,
    room_id: UUID | None = None,
) -> UUID | None:
    """A new child room of the meeting -- with ``room_id``, under that id (a
    breakout room of Jitsi, named by its node, DM-179); ``None`` if the
    meeting is not ``consumer``'s; ``MeetingClosed`` if it is closed, and no
    room. The meeting's row first; one whose term has come is closed by term
    first, in this transaction, and is closed (DM-175 rule of the touch, the
    comment of DM-179)."""
    refused: MeetingClosed | None = None
    room: UUID | None = None
    async with engine.begin() as conn:
        found = await _lock(conn, consumer, meeting_id, settle=True)
        if found is None:
            return None
        if found.closed_at is not None:
            refused = MeetingClosed(found.closed_at, str(found.closed_by))
        else:
            values: dict[str, object] = {
                "consumer_id": consumer,
                "meeting_id": meeting_id,
                "is_main": False,
            }
            if room_id is not None:
                values["id"] = room_id
            room = (
                await conn.execute(insert(rooms).values(**values).returning(rooms.c.id))
            ).scalar_one()
    if refused is not None:
        raise refused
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
        raise RoleMismatch(str(there))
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
    the meeting as the first one left it. A meeting whose term has come is
    closed by term at ``closes_at``, whoever closes it. ``None`` if the meeting
    is not ``consumer``'s."""
    async with engine.begin() as conn:
        found = await _lock(conn, consumer, meeting_id, settle=True)
        if found is None:
            return None
        if found.closed_at is None:
            await _close(conn, consumer, meeting_id, by, at)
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


async def close_due(engine: AsyncEngine, batch: int = TERM_BATCH) -> list[UUID]:
    """Close by term every open meeting whose term has come -- of every
    consumer, each as its own -- and return their ids (DM-215).

    A batch of rows is taken ``FOR NO KEY UPDATE SKIP LOCKED``: a row another
    path holds (a touch, a change, a close) is left to it, and a second pass
    at the same time takes other rows. Each meeting is closed as
    ``close_meeting`` closes by term -- at ``closes_at`` -- under its own
    savepoint: an error on one rolls back that one only, is written as a
    ``term.close_failed`` line, and the others go on. Batches follow while
    any meeting is due.
    """
    closed: list[UUID] = []
    failed: set[UUID] = set()
    while True:
        async with engine.begin() as conn:
            due = (
                await conn.execute(
                    select(meetings.c.id, meetings.c.consumer_id, meetings.c.closes_at)
                    .where(
                        meetings.c.closed_at.is_(None),
                        meetings.c.closes_at <= func.now(),
                        # one that failed in this pass waits for the next
                        meetings.c.id.not_in(failed),
                    )
                    .order_by(meetings.c.closes_at, meetings.c.id)
                    .limit(batch)
                    .with_for_update(key_share=True, skip_locked=True)
                )
            ).all()
            if not due:
                return closed
            done: list[tuple[UUID, str]] = []
            for meeting_id, consumer, closes_at in due:
                try:
                    async with conn.begin_nested():
                        await _close(conn, consumer, meeting_id, "term", closes_at)
                except Exception:
                    failed.add(meeting_id)
                    logger.exception(
                        "closing meeting %s by term failed",
                        meeting_id,
                        extra={
                            "event": "term.close_failed",
                            "ctx": {"meeting_id": str(meeting_id)},
                        },
                    )
                else:
                    done.append((meeting_id, consumer))
        for meeting_id, consumer in done:
            closed.append(meeting_id)
            logger.info(
                "meeting %s closed by term",
                meeting_id,
                extra={
                    "event": "term.closed",
                    "ctx": {"meeting_id": str(meeting_id), "consumer_id": consumer},
                },
            )


async def run_term_closing(
    engine: AsyncEngine, interval: float = TERM_INTERVAL_S
) -> None:
    """The closing of terms: a pass now, then one every ``interval``, until
    cancelled. An error of a pass is written as a ``term.pass_failed`` line
    and the next pass comes as usual: the loop ends by cancelling only."""
    while True:
        try:
            await close_due(engine)
        except Exception:
            logger.exception(
                "a pass of the closing of terms failed",
                extra={"event": "term.pass_failed"},
            )
        await asyncio.sleep(interval)


def report_loop_end(task: asyncio.Task[None]) -> None:
    """The done callback of the loop: an end that is no cancelling is a
    ``term.loop_died`` line with its cause -- the loop never dies quietly."""
    if task.cancelled():
        return
    error = task.exception()
    logger.error(
        "the closing of terms stopped: %r",
        error,
        exc_info=error,
        extra={"event": "term.loop_died"},
    )


# The participants of the role ``participant`` inside the meeting now: whose
# last event of movement in it -- by the time of the fact, then by the order
# it was written -- is ``entered``; the one asking is not counted.
INSIDE = text(
    """
    SELECT count(*) FROM (
        SELECT DISTINCT ON (e.participant_id) e.participant_id, e.kind
        FROM events e
        WHERE e.consumer_id = :consumer AND e.meeting_id = :meeting
          AND e.kind IN ('entered', 'left')
        ORDER BY e.participant_id, e.at DESC, e.id DESC
    ) AS last
    JOIN participants p
      ON p.consumer_id = :consumer AND p.meeting_id = :meeting
     AND p.participant_id = last.participant_id
    WHERE last.kind = 'entered' AND p.role = 'participant'
      AND last.participant_id <> :asking
    """
)


async def issue_entry(
    engine: AsyncEngine,
    consumer: str,
    meeting_id: UUID,
    participant_id: str,
    role: Role,
) -> UUID | None:
    """The main room a participant may enter now, the participant written --
    or ``None`` if the meeting is not ``consumer``'s (API v1 4, DM-176).

    The meeting's row is taken first; a meeting whose term has come is closed
    by term first. The refusals, in the order of API v1 4: ``MeetingClosed``,
    ``RoleMismatch``, ``TooEarly`` (the entry time of the role, against the
    database's ``now()``), ``Full`` (the role ``participant`` only: the
    others inside reach ``max_participants``; one inside already takes no
    second place). A refusal writes no participant. Entry is a check, not a
    place held: the hard limit is Jitsi's (DM-179).
    """
    refused: Exception | None = None
    room: UUID | None = None
    async with engine.begin() as conn:
        found = await _lock(conn, consumer, meeting_id, settle=True)
        if found is None:
            return None
        if found.closed_at is not None:
            refused = MeetingClosed(found.closed_at, str(found.closed_by))
        else:
            refused, room = await _admit(
                conn, consumer, meeting_id, participant_id, role
            )
    if refused is not None:
        raise refused
    return room


async def _admit(
    conn: AsyncConnection,
    consumer: str,
    meeting_id: UUID,
    participant_id: str,
    role: Role,
) -> tuple[Exception | None, UUID | None]:
    """The checks of an open meeting whose row ``conn`` holds, in the order
    of API v1 4; on none refusing, the participant written and the main room."""
    there = (
        await conn.execute(
            select(participants.c.role).where(
                participants.c.consumer_id == consumer,
                participants.c.meeting_id == meeting_id,
                participants.c.participant_id == participant_id,
            )
        )
    ).scalar_one_or_none()
    if there is not None and there != role:
        return RoleMismatch(str(there)), None
    entry_from = (
        meetings.c.host_entry_from
        if role == "host"
        else meetings.c.participant_entry_from
    )
    meeting = (
        await conn.execute(
            select(
                entry_from.label("opens_at"),
                (entry_from > func.now()).label("early"),
                meetings.c.max_participants,
            ).where(meetings.c.id == meeting_id, meetings.c.consumer_id == consumer)
        )
    ).one()
    if meeting.early:
        return TooEarly(meeting.opens_at), None
    if role == "participant":
        inside = (
            await conn.execute(
                INSIDE,
                {"consumer": consumer, "meeting": meeting_id, "asking": participant_id},
            )
        ).scalar_one()
        if inside >= meeting.max_participants:
            return Full(meeting.max_participants), None
    if there is None:
        await conn.execute(
            insert(participants).values(
                consumer_id=consumer,
                meeting_id=meeting_id,
                participant_id=participant_id,
                role=role,
            )
        )
    room: UUID = (
        await conn.execute(
            select(rooms.c.id).where(
                rooms.c.consumer_id == consumer,
                rooms.c.meeting_id == meeting_id,
                rooms.c.is_main,
            )
        )
    ).scalar_one()
    return None, room


# -- the feed (DM-177) -----------------------------------------------------------

# A feed's position: (the id of the transaction that wrote an event, the
# event's id). Events are read in that order, and only those whose
# transaction is older than every transaction still running -- the snapshot's
# xmin: every transaction below it is over, every one to come gets an id at or
# above it, so an event read past is never followed by one before it.
Position = tuple[int, int]
START: Position = (0, 0)

FEED = text(
    """
    SELECT e.id, e.tx::text AS tx_text, e.meeting_id, e.room_id,
           e.participant_id, e.kind, e.at, e.closed_by
    FROM events e
    WHERE e.consumer_id = :consumer
      AND (e.tx, e.id) > (CAST(:tx AS xid8), CAST(:id AS bigint))
      AND e.tx < pg_snapshot_xmin(pg_current_snapshot())
    ORDER BY e.tx, e.id
    LIMIT :limit
    """
)

# Events past the position the cut-off holds back: written by transactions
# not yet below xmin -- running, or behind one still running.
HELD = text(
    """
    SELECT EXISTS (
        SELECT 1 FROM events e
        WHERE e.consumer_id = :consumer
          AND (e.tx, e.id) > (CAST(:tx AS xid8), CAST(:id AS bigint))
          AND e.tx >= pg_snapshot_xmin(pg_current_snapshot())
    )
    """
)

# The oldest transaction with an id this session can see: the one that holds
# xmin, if its role lets this session see it.
OLDEST_WRITER = text(
    """
    SELECT pid, extract(epoch FROM now() - xact_start)::float8 AS age_s
    FROM pg_stat_activity
    WHERE backend_xid IS NOT NULL AND pid <> pg_backend_pid()
      AND xact_start IS NOT NULL
    ORDER BY age(backend_xid) DESC
    LIMIT 1
    """
)


@dataclass(frozen=True)
class Holder:
    """The transaction that holds a feed back, as far as it can be seen."""

    pid: int
    age_s: float


@dataclass(frozen=True)
class FeedPage:
    """Events past a position, the position after them, and -- when there are
    none -- whether events are there but held back, and by whom if seen."""

    events: list[Event]
    position: Position
    held: bool = False
    holder: Holder | None = None


async def oldest_writer(conn: AsyncConnection) -> Holder | None:
    """The transaction that holds xmin, or ``None`` if this role cannot see it."""
    row = (await conn.execute(OLDEST_WRITER)).first()
    if row is None:
        return None
    return Holder(pid=int(row.pid), age_s=float(row.age_s))


async def feed(
    engine: AsyncEngine, consumer: str, after: Position, limit: int
) -> FeedPage:
    """``consumer``'s events past ``after``, at most ``limit``, in the order of
    their transactions, in one short transaction of its own.

    None is ever lost: an event of a transaction still running, and every
    event after it, waits until that transaction is over. With none to give,
    the page says whether events are held back that way, and by whom."""
    tx, event_id = after
    params = {"consumer": consumer, "tx": tx, "id": event_id}
    async with engine.begin() as conn:
        rows = (await conn.execute(FEED, {**params, "limit": limit})).all()
        if rows:
            last = rows[-1]
            events = [
                Event(
                    id=int(r.id),
                    meeting_id=r.meeting_id,
                    room_id=r.room_id,
                    participant_id=r.participant_id,
                    kind=r.kind,
                    at=r.at,
                    key=None,
                    closed_by=r.closed_by,
                )
                for r in rows
            ]
            return FeedPage(events=events, position=(int(last.tx_text), int(last.id)))
        held = bool((await conn.execute(HELD, params)).scalar_one())
        holder = await oldest_writer(conn) if held else None
    return FeedPage(events=[], position=after, held=held, holder=holder)


# -- prosody -> app (DM-179) -------------------------------------------------------

# The reason prosody destroys a room with when a moderator ends the meeting
# for everyone (mod_end_conference) -- and when app ends the call
# (mod_muc_end_meeting, DM-216): the text alone does not tell the two apart.
# Order does: app closes the meeting in the base before it ends the call, so
# this reason on an open meeting is its host's (DM-170 addition of 28.11).
TERMINATED = "The meeting has been terminated"


class NotMeet(Exception):  # noqa: N818 -- a refusal of the internal path
    """The room names no main room of a meeting of meet."""


class TooEarlyForAll(Exception):  # noqa: N818 -- a refusal of the internal path
    """No role may enter yet: the room is not to be made yet."""


@dataclass(frozen=True)
class Reservation:
    """What prosody may make a conference with: the meeting's main room, how
    long it may last."""

    meeting_id: UUID
    room_id: UUID
    duration_s: int


MAIN_ROOM = text(
    """
    SELECT r.meeting_id, r.consumer_id
    FROM rooms r
    WHERE r.id = :room AND r.is_main
    """
)

ENTRY_AND_TERM = text(
    """
    SELECT
      host_entry_from IS NOT NULL AND host_entry_from > now()
        AND participant_entry_from IS NOT NULL AND participant_entry_from > now()
        AS early,
      greatest(1, ceil(extract(epoch FROM closes_at - now())))::bigint AS duration_s
    FROM meetings
    WHERE id = :meeting AND consumer_id = :consumer
    """
)


async def _main_room(conn: AsyncConnection, room_id: UUID) -> tuple[UUID, str] | None:
    """The meeting and consumer a main room belongs to -- from the base, never
    from what the caller says."""
    row = (await conn.execute(MAIN_ROOM, {"room": room_id})).first()
    return None if row is None else (row.meeting_id, str(row.consumer_id))


async def reserve(engine: AsyncEngine, room_id: UUID) -> Reservation:
    """May prosody make the conference of ``room_id`` now: its meeting's main
    room, open, its entry open to some role. The meeting's row first; one whose
    term has come is closed by term first, and is closed. ``duration_s`` -- to
    the meeting's term, at least 1. Refusals: ``NotMeet``, ``MeetingClosed``,
    ``TooEarlyForAll``."""
    refused: Exception | None = None
    reservation: Reservation | None = None
    async with engine.begin() as conn:
        owner = await _main_room(conn, room_id)
        if owner is None:
            raise NotMeet(str(room_id))
        meeting_id, consumer = owner
        found = await _lock(conn, consumer, meeting_id, settle=True)
        if found is None:
            raise NotMeet(str(room_id))
        if found.closed_at is not None:
            refused = MeetingClosed(found.closed_at, str(found.closed_by))
        else:
            row = (
                await conn.execute(
                    ENTRY_AND_TERM, {"meeting": meeting_id, "consumer": consumer}
                )
            ).one()
            if row.early:
                refused = TooEarlyForAll(str(room_id))
            else:
                reservation = Reservation(meeting_id, room_id, int(row.duration_s))
    if refused is not None:
        raise refused
    if reservation is None:
        raise RuntimeError("a reservation neither made nor refused")
    return reservation


async def jitsi_event(
    engine: AsyncEngine,
    main_room_id: UUID,
    room_id: UUID,
    participant_id: str,
    kind: Movement,
    at: datetime,
    key: str,
) -> int:
    """A movement prosody saw, written once per ``key``: in the meeting whose
    main room is ``main_room_id`` -- found in the base -- and in ``room_id``,
    the main room or a breakout room, which is written as a room of the
    meeting at its first event. ``NotMeet`` -- no such main room or a room of
    another meeting; ``MeetingClosed`` -- a new breakout room of a closed one."""
    async with engine.connect() as conn:
        owner = await _main_room(conn, main_room_id)
        known = (
            await conn.execute(select(rooms.c.meeting_id).where(rooms.c.id == room_id))
        ).first()
    if owner is None:
        raise NotMeet(str(main_room_id))
    meeting_id, consumer = owner
    if known is None:
        await add_room(engine, consumer, meeting_id, room_id)
    elif known.meeting_id != meeting_id:
        raise NotMeet(str(room_id))
    written = await record_event(
        engine, consumer, meeting_id, kind, room_id, participant_id, at, key
    )
    if written is None:
        raise NotMeet(str(main_room_id))
    return written


async def room_destroyed(
    engine: AsyncEngine, room_id: UUID, reason: str | None, at: datetime
) -> Meeting | None:
    """prosody destroyed a room. A main room destroyed with ``TERMINATED`` on
    an open meeting -- its host ended it: the meeting is closed by ``host``.
    Every other end (it emptied, its duration ran out) closes nothing; the
    touch closes a meeting whose term has come by term. A breakout room's end
    closes nothing (TZ 5.4). ``None`` -- not a main room of meet."""
    async with engine.connect() as conn:
        owner = await _main_room(conn, room_id)
    if owner is None:
        return None
    meeting_id, consumer = owner
    if reason == TERMINATED:
        return await close_meeting(engine, consumer, meeting_id, "host", at)
    return await get_meeting(engine, consumer, meeting_id)
