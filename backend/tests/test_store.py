"""The data layer: every path isolated by consumer (par0 6.2), repeats that
write once, the order of locks (par0 8) -- DM-174.

``alpha`` and ``beta`` are two consumers. Every isolation test is a pair:
``alpha`` sees or writes its own (``Y is there and not empty``) and ``beta``,
with alpha's ids, sees nothing and writes nothing (``X is not``).
"""

import asyncio
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.database import make_engine
from app.store import (
    CreationKeyReused,
    Meeting,
    MeetingClosed,
    MeetingParams,
    RoleMismatch,
    add_room,
    close_meeting,
    create_meeting,
    ensure_participant,
    get_meeting,
    meeting_events,
    record_event,
)

ALPHA = "alpha"
BETA = "beta"
# Now, to the second: a fixed date would put the terms of PARAMS in the past
# some day, and a touched meeting whose term has come is closed (DM-175).
NOW = datetime.now(UTC).replace(microsecond=0)
PARAMS = MeetingParams(max_participants=2, closes_at=NOW + timedelta(days=5))

# How long a test waits to see a transaction wait on a lock; a deadlock is
# found by Postgres after deadlock_timeout (1 s by default).
LOCK_WAIT_S = 10.0


@pytest.fixture
def engine(migrated_db: str) -> Iterator[AsyncEngine]:
    made = make_engine(migrated_db)
    yield made
    asyncio.run(made.dispose())


def run[T](engine: AsyncEngine, work: Callable[[], Awaitable[T]]) -> T:
    """``work`` in a fresh event loop; the engine's connections are per use."""

    async def go() -> T:
        try:
            return await work()
        finally:
            await engine.dispose()

    return asyncio.run(go())


async def count(engine: AsyncEngine, statement: str, **params: object) -> int:
    async with engine.connect() as conn:
        found = await conn.scalar(text(statement), params)
    return int(found)


async def new_meeting(
    engine: AsyncEngine,
    consumer: str,
    params: MeetingParams,
    creation_key: str | None = None,
) -> Meeting:
    """``create_meeting`` without its ``created``: these tests read the meeting.

    Changed by DM-175: ``create_meeting`` returns the pair (meeting, created
    now); ``test_a_creation_key_repeated_returns_the_same_meeting`` checks the
    second.
    """
    meeting, _ = await create_meeting(engine, consumer, params, creation_key)
    return meeting


async def _meeting_with_people(engine: AsyncEngine) -> Meeting:
    meeting = await new_meeting(engine, ALPHA, PARAMS)
    await ensure_participant(engine, ALPHA, meeting.id, "p-1", "participant")
    await ensure_participant(engine, ALPHA, meeting.id, "h-1", "host")
    return meeting


# -- meetings ---------------------------------------------------------------


def test_a_meeting_is_created_with_its_main_room(engine: AsyncEngine) -> None:
    async def work() -> tuple[Meeting, Meeting | None, int]:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        read = await get_meeting(engine, ALPHA, meeting.id)
        rooms = await count(
            engine,
            "SELECT count(*) FROM rooms WHERE meeting_id = :m AND is_main",
            m=meeting.id,
        )
        return meeting, read, rooms

    meeting, read, rooms = run(engine, work)
    assert read == meeting
    assert rooms == 1
    assert meeting.params == PARAMS
    assert meeting.closed_at is None


def test_the_defaults_of_a_meeting(engine: AsyncEngine) -> None:
    """Without the optional parameters: participants wait for the host, and
    entry is not held back for either role (TZ 5.3)."""
    params = MeetingParams(max_participants=1, closes_at=NOW)
    meeting = run(engine, lambda: new_meeting(engine, ALPHA, params))
    assert meeting.params.wait_for_host is True
    assert meeting.params.host_entry_from is None
    assert meeting.params.participant_entry_from is None


def test_max_participants_and_closes_at_have_no_default() -> None:
    with pytest.raises(TypeError):
        MeetingParams(closes_at=NOW)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        MeetingParams(max_participants=2)  # type: ignore[call-arg]


def test_a_time_without_a_zone_is_refused() -> None:
    with pytest.raises(ValueError, match="closes_at has no time zone"):
        MeetingParams(max_participants=2, closes_at=datetime(2026, 11, 27))


@pytest.mark.parametrize("limit", [0, -1])
def test_a_limit_below_one_is_refused_and_nothing_written(
    engine: AsyncEngine, limit: int
) -> None:
    params = MeetingParams(max_participants=limit, closes_at=NOW)
    with pytest.raises(IntegrityError, match="meetings_max_participants_check"):
        run(engine, lambda: new_meeting(engine, ALPHA, params))
    assert run(engine, lambda: count(engine, "SELECT count(*) FROM meetings")) == 0


def test_the_entry_times_by_role_are_kept(engine: AsyncEngine) -> None:
    params = MeetingParams(
        max_participants=3,
        closes_at=NOW + timedelta(hours=3),
        wait_for_host=False,
        host_entry_from=NOW - timedelta(minutes=15),
        participant_entry_from=NOW - timedelta(minutes=5),
    )
    meeting = run(engine, lambda: new_meeting(engine, ALPHA, params))
    assert meeting.params == params


def test_a_creation_key_repeated_returns_the_same_meeting(engine: AsyncEngine) -> None:
    async def work() -> tuple[tuple[Meeting, bool], tuple[Meeting, bool], int, int]:
        first = await create_meeting(engine, ALPHA, PARAMS, creation_key="lesson-1")
        again = await create_meeting(engine, ALPHA, PARAMS, creation_key="lesson-1")
        meetings = await count(engine, "SELECT count(*) FROM meetings")
        rooms = await count(engine, "SELECT count(*) FROM rooms")
        return first, again, meetings, rooms

    first, again, meetings, rooms = run(engine, work)
    assert first[1] is True
    assert again == (first[0], False)
    assert (meetings, rooms) == (1, 1)


def test_a_creation_key_with_other_parameters_is_refused(engine: AsyncEngine) -> None:
    other = MeetingParams(max_participants=9, closes_at=PARAMS.closes_at)

    async def work() -> None:
        await new_meeting(engine, ALPHA, PARAMS, creation_key="lesson-1")
        await new_meeting(engine, ALPHA, other, creation_key="lesson-1")

    with pytest.raises(CreationKeyReused):
        run(engine, work)
    assert run(engine, lambda: count(engine, "SELECT count(*) FROM meetings")) == 1


def test_without_a_creation_key_a_repeat_is_a_second_meeting(
    engine: AsyncEngine,
) -> None:
    async def work() -> tuple[Meeting, Meeting]:
        return (
            await new_meeting(engine, ALPHA, PARAMS),
            await new_meeting(engine, ALPHA, PARAMS),
        )

    first, second = run(engine, work)
    assert first.id != second.id


def test_isolation_creation_keys_are_each_consumers_own(engine: AsyncEngine) -> None:
    """beta's equal key is beta's meeting; alpha's repeat finds alpha's, not
    one of the two."""

    async def work() -> tuple[Meeting, Meeting, Meeting, int]:
        mine = await new_meeting(engine, ALPHA, PARAMS, creation_key="lesson-1")
        theirs = await new_meeting(engine, BETA, PARAMS, creation_key="lesson-1")
        again = await new_meeting(engine, ALPHA, PARAMS, creation_key="lesson-1")
        return mine, theirs, again, await count(engine, "SELECT count(*) FROM meetings")

    mine, theirs, again, meetings = run(engine, work)
    assert mine.id != theirs.id
    assert again == mine
    assert meetings == 2


def test_isolation_a_meeting_is_read_by_its_consumer_only(engine: AsyncEngine) -> None:
    async def work() -> tuple[Meeting, Meeting | None, Meeting | None]:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        return (
            meeting,
            await get_meeting(engine, ALPHA, meeting.id),
            await get_meeting(engine, BETA, meeting.id),
        )

    meeting, mine, theirs = run(engine, work)
    assert mine == meeting
    assert theirs is None


def test_a_meeting_that_does_not_exist_is_none(engine: AsyncEngine) -> None:
    assert run(engine, lambda: get_meeting(engine, ALPHA, uuid4())) is None


def test_two_creations_at_once_with_one_key_make_one_meeting(
    engine: AsyncEngine,
) -> None:
    """A creation that waits on another's uncommitted key gets its meeting."""

    async def work() -> tuple[Meeting, UUID, int]:
        async with engine.connect() as holder:
            await holder.begin()
            held = (
                await holder.execute(
                    text(
                        "INSERT INTO meetings (consumer_id, creation_key,"
                        " max_participants, closes_at) VALUES ('alpha', 'k', 2, :c)"
                        " RETURNING id"
                    ),
                    {"c": PARAMS.closes_at},
                )
            ).scalar_one()
            await holder.execute(
                text(
                    "INSERT INTO rooms (consumer_id, meeting_id, is_main)"
                    " VALUES ('alpha', :m, true)"
                ),
                {"m": held},
            )
            racing = asyncio.create_task(
                new_meeting(engine, ALPHA, PARAMS, creation_key="k")
            )
            await wait_for_lock(engine, holder)
            await holder.commit()
        made = await racing
        return made, held, await count(engine, "SELECT count(*) FROM meetings")

    made, held, meetings = run(engine, work)
    assert made.id == held
    assert meetings == 1


# -- rooms ------------------------------------------------------------------


def test_a_child_room_is_added(engine: AsyncEngine) -> None:
    async def work() -> tuple[UUID | None, int]:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        room = await add_room(engine, ALPHA, meeting.id)
        children = await count(
            engine,
            "SELECT count(*) FROM rooms WHERE meeting_id = :m AND NOT is_main",
            m=meeting.id,
        )
        return room, children

    room, children = run(engine, work)
    assert room is not None
    assert children == 1


def test_a_closed_meeting_takes_no_room(engine: AsyncEngine) -> None:
    async def work() -> UUID:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        await close_meeting(engine, ALPHA, meeting.id, "host", NOW)
        return meeting.id

    meeting_id = run(engine, work)
    with pytest.raises(MeetingClosed):
        run(engine, lambda: add_room(engine, ALPHA, meeting_id))
    assert run(engine, lambda: count(engine, "SELECT count(*) FROM rooms")) == 1


def test_isolation_a_room_is_added_by_the_meetings_consumer_only(
    engine: AsyncEngine,
) -> None:
    async def work() -> tuple[UUID | None, UUID | None, int]:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        theirs = await add_room(engine, BETA, meeting.id)
        mine = await add_room(engine, ALPHA, meeting.id)
        return theirs, mine, await count(engine, "SELECT count(*) FROM rooms")

    theirs, mine, rooms = run(engine, work)
    assert theirs is None
    assert mine is not None
    assert rooms == 2


def test_a_room_cannot_point_at_a_meeting_of_another_consumer(
    engine: AsyncEngine,
) -> None:
    """The schema itself: a row of ``beta`` naming alpha's meeting."""

    async def work() -> None:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO rooms (consumer_id, meeting_id, is_main)"
                    " VALUES ('beta', :m, false)"
                ),
                {"m": meeting.id},
            )

    with pytest.raises(IntegrityError, match="rooms_meeting_fkey"):
        run(engine, work)


def test_a_room_waits_for_a_close_in_progress_and_is_refused(
    engine: AsyncEngine,
) -> None:
    """``add_room`` locks the meeting first: a close in progress holds it, the
    room waits and then sees the meeting closed -- no open room of a closed
    meeting."""

    async def work() -> tuple[BaseException | UUID | None, int]:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        async with engine.connect() as closer:
            await closer.begin()
            await lock_meeting(closer, meeting.id)
            await closer.execute(
                text(
                    "UPDATE meetings SET closed_at = :t, closed_by = 'host'"
                    " WHERE id = :m"
                ),
                {"t": NOW, "m": meeting.id},
            )
            racing = asyncio.create_task(add_room(engine, ALPHA, meeting.id))
            await wait_for_lock(engine, closer)
            await closer.commit()
        outcome: BaseException | UUID | None
        try:
            outcome = await racing
        except MeetingClosed as refused:
            outcome = refused
        return outcome, await count(engine, "SELECT count(*) FROM rooms")

    outcome, rooms = run(engine, work)
    assert isinstance(outcome, MeetingClosed)
    assert rooms == 1


# -- participants -------------------------------------------------------------


def test_a_participant_is_written_once(engine: AsyncEngine) -> None:
    async def work() -> tuple[bool | None, bool | None, bool | None, int]:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        first = await ensure_participant(
            engine, ALPHA, meeting.id, "p-1", "participant"
        )
        again = await ensure_participant(
            engine, ALPHA, meeting.id, "p-1", "participant"
        )
        host = await ensure_participant(engine, ALPHA, meeting.id, "h-1", "host")
        return (
            first,
            again,
            host,
            await count(engine, "SELECT count(*) FROM participants"),
        )

    first, again, host, written = run(engine, work)
    assert (first, again, host) == (True, False, True)
    assert written == 2


def test_a_participant_with_another_role_is_refused(engine: AsyncEngine) -> None:
    async def work() -> None:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        await ensure_participant(engine, ALPHA, meeting.id, "p-1", "participant")
        await ensure_participant(engine, ALPHA, meeting.id, "p-1", "host")

    with pytest.raises(RoleMismatch):
        run(engine, work)
    assert (
        run(
            engine,
            lambda: count(
                engine, "SELECT count(*) FROM participants WHERE role = 'host'"
            ),
        )
        == 0
    )


def test_one_id_in_two_meetings_is_two_participants(engine: AsyncEngine) -> None:
    async def work() -> int:
        for _ in range(2):
            meeting = await new_meeting(engine, ALPHA, PARAMS)
            await ensure_participant(engine, ALPHA, meeting.id, "p-1", "host")
        return await count(engine, "SELECT count(*) FROM participants")

    assert run(engine, work) == 2


def test_isolation_a_participant_is_written_by_the_meetings_consumer_only(
    engine: AsyncEngine,
) -> None:
    async def work() -> tuple[bool | None, bool | None, int]:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        theirs = await ensure_participant(engine, BETA, meeting.id, "p-1", "host")
        mine = await ensure_participant(engine, ALPHA, meeting.id, "p-2", "host")
        return theirs, mine, await count(engine, "SELECT count(*) FROM participants")

    theirs, mine, written = run(engine, work)
    assert theirs is None
    assert mine is True
    assert written == 1


def test_isolation_a_participant_of_alpha_is_not_found_by_beta(
    engine: AsyncEngine,
) -> None:
    """beta repeats alpha's participant: neither ``False`` nor ``RoleMismatch``
    -- either would tell beta the participant is there."""

    async def work() -> tuple[bool | None, bool | None]:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        await ensure_participant(engine, ALPHA, meeting.id, "p-1", "participant")
        return (
            await ensure_participant(engine, BETA, meeting.id, "p-1", "participant"),
            await ensure_participant(engine, BETA, meeting.id, "p-1", "host"),
        )

    assert run(engine, work) == (None, None)


def test_a_participant_cannot_point_at_a_meeting_of_another_consumer(
    engine: AsyncEngine,
) -> None:
    async def work() -> None:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO participants (consumer_id, meeting_id,"
                    " participant_id, role) VALUES ('beta', :m, 'p-1', 'host')"
                ),
                {"m": meeting.id},
            )

    with pytest.raises(IntegrityError, match="participants_meeting_fkey"):
        run(engine, work)


# -- events -----------------------------------------------------------------


def test_an_event_is_recorded_and_read(engine: AsyncEngine) -> None:
    async def work() -> tuple[int | None, list[str]]:
        meeting = await _meeting_with_people(engine)
        written = await record_event(
            engine, ALPHA, meeting.id, "entered", meeting.main_room_id, "p-1", NOW, "e1"
        )
        read = await meeting_events(engine, ALPHA, meeting.id)
        return written, [f"{e.kind}:{e.participant_id}:{e.key}" for e in read]

    written, read = run(engine, work)
    assert written is not None
    assert read == ["entered:p-1:e1"]


def test_a_repeated_event_key_writes_no_second_row(engine: AsyncEngine) -> None:
    async def work() -> tuple[int | None, int | None, int]:
        meeting = await _meeting_with_people(engine)
        room = meeting.main_room_id
        first = await record_event(
            engine, ALPHA, meeting.id, "entered", room, "p-1", NOW, "e1"
        )
        again = await record_event(
            engine, ALPHA, meeting.id, "entered", room, "p-1", NOW, "e1"
        )
        return first, again, await count(engine, "SELECT count(*) FROM events")

    first, again, written = run(engine, work)
    assert first is not None
    assert again == first
    assert written == 1


def test_one_key_in_two_meetings_is_two_events(engine: AsyncEngine) -> None:
    async def work() -> int:
        for _ in range(2):
            meeting = await _meeting_with_people(engine)
            await record_event(
                engine, ALPHA, meeting.id, "left", meeting.main_room_id, "p-1", NOW, "e"
            )
        return await count(engine, "SELECT count(*) FROM events")

    assert run(engine, work) == 2


def test_two_events_at_once_with_one_key_are_one_row(engine: AsyncEngine) -> None:
    """The second writer waits on the first's uncommitted key, then returns
    the first's row: one row, one id."""

    async def work() -> tuple[int, int | None, int]:
        meeting = await _meeting_with_people(engine)
        async with engine.connect() as holder:
            await holder.begin()
            held = (
                await holder.execute(
                    text(
                        "INSERT INTO events (consumer_id, meeting_id, room_id,"
                        " participant_id, kind, at, key) VALUES ('alpha', :m, :r,"
                        " 'p-1', 'entered', :t, 'e1') RETURNING id"
                    ),
                    {"m": meeting.id, "r": meeting.main_room_id, "t": NOW},
                )
            ).scalar_one()
            racing = asyncio.create_task(
                record_event(
                    engine,
                    ALPHA,
                    meeting.id,
                    "entered",
                    meeting.main_room_id,
                    "p-1",
                    NOW,
                    "e1",
                )
            )
            await wait_for_lock(engine, holder)
            await holder.commit()
        return (
            int(held),
            await racing,
            await count(engine, "SELECT count(*) FROM events"),
        )

    held, racing, written = run(engine, work)
    assert racing == held
    assert written == 1


def test_many_writers_of_one_event_key_leave_one_row(engine: AsyncEngine) -> None:
    async def work() -> tuple[set[int | None], int]:
        meeting = await _meeting_with_people(engine)
        ids = await asyncio.gather(
            *(
                record_event(
                    engine,
                    ALPHA,
                    meeting.id,
                    "left",
                    meeting.main_room_id,
                    "p-1",
                    NOW,
                    "same",
                )
                for _ in range(8)
            )
        )
        return set(ids), await count(engine, "SELECT count(*) FROM events")

    ids, written = run(engine, work)
    assert len(ids) == 1
    assert None not in ids
    assert written == 1


def test_isolation_an_event_is_written_by_the_meetings_consumer_only(
    engine: AsyncEngine,
) -> None:
    async def work() -> tuple[int | None, int]:
        meeting = await _meeting_with_people(engine)
        theirs = await record_event(
            engine, BETA, meeting.id, "entered", meeting.main_room_id, "p-1", NOW, "e1"
        )
        return theirs, await count(engine, "SELECT count(*) FROM events")

    theirs, written = run(engine, work)
    assert theirs is None
    assert written == 0


def test_isolation_beta_learns_nothing_of_alphas_event_key(
    engine: AsyncEngine,
) -> None:
    async def work() -> tuple[int | None, int | None]:
        meeting = await _meeting_with_people(engine)
        mine = await record_event(
            engine, ALPHA, meeting.id, "entered", meeting.main_room_id, "p-1", NOW, "e1"
        )
        theirs = await record_event(
            engine, BETA, meeting.id, "entered", meeting.main_room_id, "p-1", NOW, "e1"
        )
        return mine, theirs

    mine, theirs = run(engine, work)
    assert mine is not None
    assert theirs is None


def test_isolation_events_are_read_by_the_meetings_consumer_only(
    engine: AsyncEngine,
) -> None:
    async def work() -> tuple[int, int]:
        meeting = await _meeting_with_people(engine)
        await record_event(
            engine, ALPHA, meeting.id, "entered", meeting.main_room_id, "p-1", NOW, "e1"
        )
        return (
            len(await meeting_events(engine, ALPHA, meeting.id)),
            len(await meeting_events(engine, BETA, meeting.id)),
        )

    assert run(engine, work) == (1, 0)


def test_an_event_cannot_name_a_room_of_another_meeting(engine: AsyncEngine) -> None:
    async def work() -> None:
        meeting = await _meeting_with_people(engine)
        other = await new_meeting(engine, ALPHA, PARAMS)
        await record_event(
            engine, ALPHA, meeting.id, "entered", other.main_room_id, "p-1", NOW, "e1"
        )

    with pytest.raises(IntegrityError, match="events_room_fkey"):
        run(engine, work)
    assert run(engine, lambda: count(engine, "SELECT count(*) FROM events")) == 0


def test_an_event_cannot_name_a_participant_not_of_the_meeting(
    engine: AsyncEngine,
) -> None:
    async def work() -> None:
        meeting = await _meeting_with_people(engine)
        await record_event(
            engine,
            ALPHA,
            meeting.id,
            "entered",
            meeting.main_room_id,
            "nobody",
            NOW,
            "e",
        )

    with pytest.raises(IntegrityError, match="events_participant_fkey"):
        run(engine, work)
    assert run(engine, lambda: count(engine, "SELECT count(*) FROM events")) == 0


def test_an_event_cannot_point_at_a_meeting_of_another_consumer(
    engine: AsyncEngine,
) -> None:
    async def work() -> None:
        meeting = await _meeting_with_people(engine)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO events (consumer_id, meeting_id, kind, at,"
                    " closed_by) VALUES ('beta', :m, 'closed', :t, 'host')"
                ),
                {"m": meeting.id, "t": NOW},
            )

    with pytest.raises(IntegrityError, match="events_meeting_fkey"):
        run(engine, work)


def test_events_after_the_close_are_written(engine: AsyncEngine) -> None:
    """Leaving after the end is a fact: it is recorded."""

    async def work() -> list[str]:
        meeting = await _meeting_with_people(engine)
        await close_meeting(engine, ALPHA, meeting.id, "host", NOW)
        await record_event(
            engine, ALPHA, meeting.id, "left", meeting.main_room_id, "p-1", NOW, "l1"
        )
        return [e.kind for e in await meeting_events(engine, ALPHA, meeting.id)]

    assert run(engine, work) == ["closed", "left"]


# -- closing ------------------------------------------------------------------


def test_a_close_closes_the_meeting_its_rooms_and_writes_one_event(
    engine: AsyncEngine,
) -> None:
    async def work() -> tuple[Meeting | None, Meeting | None, int, list[str]]:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        await add_room(engine, ALPHA, meeting.id)
        first = await close_meeting(engine, ALPHA, meeting.id, "term", NOW)
        again = await close_meeting(
            engine, ALPHA, meeting.id, "host", NOW + timedelta(hours=1)
        )
        open_rooms = await count(
            engine, "SELECT count(*) FROM rooms WHERE closed_at IS NULL"
        )
        read = await meeting_events(engine, ALPHA, meeting.id)
        return first, again, open_rooms, [f"{e.kind}:{e.closed_by}" for e in read]

    first, again, open_rooms, read = run(engine, work)
    assert first is not None
    assert (first.closed_at, first.closed_by) == (NOW, "term")
    assert again == first
    assert open_rooms == 0
    assert read == ["closed:term"]


def test_a_second_closed_event_of_a_meeting_is_refused_by_the_schema(
    engine: AsyncEngine,
) -> None:
    async def work() -> None:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        await close_meeting(engine, ALPHA, meeting.id, "host", NOW)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO events (consumer_id, meeting_id, kind, at,"
                    " closed_by) VALUES ('alpha', :m, 'closed', :t, 'term')"
                ),
                {"m": meeting.id, "t": NOW},
            )

    with pytest.raises(IntegrityError, match="events_one_closed_per_meeting"):
        run(engine, work)


def test_isolation_a_meeting_is_closed_by_its_consumer_only(
    engine: AsyncEngine,
) -> None:
    async def work() -> tuple[Meeting | None, Meeting | None, Meeting | None]:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        theirs = await close_meeting(engine, BETA, meeting.id, "consumer", NOW)
        after = await get_meeting(engine, ALPHA, meeting.id)
        mine = await close_meeting(engine, ALPHA, meeting.id, "consumer", NOW)
        return theirs, after, mine

    theirs, after, mine = run(engine, work)
    assert theirs is None
    assert after is not None and after.closed_at is None
    assert mine is not None and mine.closed_by == "consumer"


def test_the_close_takes_the_meeting_before_its_rooms(engine: AsyncEngine) -> None:
    """The order of locks (par0 8): a transaction that holds the meeting and
    then takes the main room, in the order every path keeps, runs beside a
    close and both finish. A close that took its rooms before the meeting
    would deadlock with it -- Postgres would abort one of the two."""

    async def work() -> Meeting | None:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        async with engine.connect() as keeper:
            await keeper.begin()
            await lock_meeting(keeper, meeting.id)
            closing = asyncio.create_task(
                close_meeting(engine, ALPHA, meeting.id, "host", NOW)
            )
            await wait_for_lock(engine, keeper)
            await keeper.execute(
                text("SELECT id FROM rooms WHERE id = :r FOR NO KEY UPDATE"),
                {"r": meeting.main_room_id},
            )
            await keeper.commit()
        return await closing

    closed = run(engine, work)
    assert closed is not None
    assert closed.closed_by == "host"


def test_the_lock_test_does_build_a_deadlock_on_the_wrong_order(
    engine: AsyncEngine,
) -> None:
    """The harness of the test above against a transaction that takes the
    room and then the meeting -- the wrong order: Postgres finds a deadlock.
    So the test above would see one, were the close's order wrong."""

    async def work() -> list[str]:
        meeting = await new_meeting(engine, ALPHA, PARAMS)
        aborted: list[str] = []
        async with engine.connect() as keeper, engine.connect() as other:
            await keeper.begin()
            await other.begin()
            await lock_meeting(keeper, meeting.id)
            await other.execute(
                text("SELECT id FROM rooms WHERE id = :r FOR NO KEY UPDATE"),
                {"r": meeting.main_room_id},
            )
            wrong = asyncio.create_task(lock_meeting(other, meeting.id))
            await wait_for_lock(engine, keeper)
            try:
                await keeper.execute(
                    text("SELECT id FROM rooms WHERE id = :r FOR NO KEY UPDATE"),
                    {"r": meeting.main_room_id},
                )
            except DBAPIError as error:
                aborted.append(str(error))
            await keeper.rollback()
            try:
                await wrong
            except DBAPIError as error:
                aborted.append(str(error))
            await other.rollback()
        return aborted

    aborted = run(engine, work)
    assert len(aborted) == 1
    assert "deadlock detected" in aborted[0]


# -- helpers --------------------------------------------------------------------


async def lock_meeting(conn: AsyncConnection, meeting_id: UUID) -> None:
    await conn.execute(
        text("SELECT id FROM meetings WHERE id = :m FOR NO KEY UPDATE"),
        {"m": meeting_id},
    )


async def wait_for_lock(engine: AsyncEngine, holder: AsyncConnection) -> None:
    """Until another backend waits on a lock ``holder`` holds; a writer that
    never waits fails the test."""
    raw = await holder.get_raw_connection()
    holder_pid = raw.driver_connection.get_server_pid()  # type: ignore[union-attr]
    deadline = asyncio.get_running_loop().time() + LOCK_WAIT_S
    while asyncio.get_running_loop().time() < deadline:
        async with engine.connect() as watcher:
            waiting = await watcher.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE :holder = ANY(pg_blocking_pids(pid))"
                ),
                {"holder": holder_pid},
            )
        if waiting:
            return
        await asyncio.sleep(0.02)
    pytest.fail("no transaction waited on the lock")
