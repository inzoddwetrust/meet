"""The closing of terms (DM-215): a meeting nobody touches is closed by term
at its term, once, within the bound; beside the other closers, a second
pass, errors and a stop."""

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

import app.main
import app.store as store
from app.config import Settings
from app.database import make_engine
from app.main import create_app
from app.store import (
    TERM_DELAY_BOUND_S,
    MeetingParams,
    close_due,
    close_meeting,
    get_meeting,
    run_term_closing,
    update_meeting,
)
from tests.test_store import count, lock_meeting, new_meeting

ALPHA, BETA = "alpha", "beta"


def ago(**delta: float) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) - timedelta(**delta)


def ahead(**delta: float) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) + timedelta(**delta)


@pytest.fixture
def engine(migrated_db: str) -> Iterator[AsyncEngine]:
    made = make_engine(migrated_db)
    yield made
    asyncio.run(made.dispose())


def run[T](engine: AsyncEngine, work: Callable[[], Awaitable[T]]) -> T:
    async def go() -> T:
        try:
            return await work()
        finally:
            await engine.dispose()

    return asyncio.run(go())


async def meeting_at(
    engine: AsyncEngine, term: datetime, consumer: str = ALPHA
) -> UUID:
    meeting = await new_meeting(
        engine, consumer, MeetingParams(max_participants=2, closes_at=term)
    )
    return meeting.id


async def facts(engine: AsyncEngine, meeting_id: UUID) -> tuple[object, ...]:
    """closed_at, closed_by, the closed events as (at, by, consumer), open rooms."""
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT closed_at, closed_by FROM meetings WHERE id = :m"),
                {"m": meeting_id},
            )
        ).one()
        found = await conn.execute(
            text(
                "SELECT at, closed_by, consumer_id FROM events"
                " WHERE meeting_id = :m AND kind = 'closed' ORDER BY id"
            ),
            {"m": meeting_id},
        )
        closings = [tuple(r) for r in found]
        open_rooms = await conn.scalar(
            text(
                "SELECT count(*) FROM rooms WHERE meeting_id = :m AND closed_at IS NULL"
            ),
            {"m": meeting_id},
        )
    return row.closed_at, row.closed_by, closings, open_rooms


async def many_due(engine: AsyncEngine, n: int, consumer: str = ALPHA) -> None:
    """``n`` open meetings whose term came, each with its main room."""
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "WITH made AS (INSERT INTO meetings (consumer_id, max_participants,"
                " closes_at) SELECT :c, 2, now() - make_interval(secs => g)"
                " FROM generate_series(1, :n) AS g RETURNING id)"
                " INSERT INTO rooms (consumer_id, meeting_id, is_main)"
                " SELECT :c, id, true FROM made"
            ),
            {"c": consumer, "n": n},
        )


# -- a pass -----------------------------------------------------------------


def test_a_meeting_whose_term_has_come_is_closed_by_term_at_its_term(
    engine: AsyncEngine,
) -> None:
    term = ago(minutes=3)

    async def work() -> tuple[list[UUID], UUID, tuple[object, ...]]:
        meeting_id = await meeting_at(engine, term)
        closed = await close_due(engine)
        return closed, meeting_id, await facts(engine, meeting_id)

    closed, meeting_id, found = run(engine, work)
    assert closed == [meeting_id]
    assert found == (term, "term", [(term, "term", ALPHA)], 0)


def test_a_meeting_before_its_term_is_left_open(engine: AsyncEngine) -> None:
    async def work() -> tuple[list[UUID], tuple[object, ...]]:
        meeting_id = await meeting_at(engine, ahead(minutes=1))
        due_id = await meeting_at(engine, ago(seconds=1))
        closed = await close_due(engine)
        assert closed == [due_id]
        return closed, await facts(engine, meeting_id)

    _, found = run(engine, work)
    assert found == (None, None, [], 1)


@pytest.mark.parametrize("by", ["consumer", "host", "term"])
def test_a_meeting_closed_before_keeps_its_closing(
    engine: AsyncEngine, by: str
) -> None:
    """Closed by the consumer, the host or a touch: not taken, one event."""
    when = ago(minutes=10)

    async def work() -> tuple[list[UUID], tuple[object, ...]]:
        meeting_id = await meeting_at(engine, ago(minutes=1))
        if by == "term":
            await get_meeting(engine, ALPHA, meeting_id)
        else:
            await close_meeting(engine, ALPHA, meeting_id, by, when)  # type: ignore[arg-type]
        before = await facts(engine, meeting_id)
        closed = await close_due(engine)
        assert await facts(engine, meeting_id) == before
        return closed, before

    closed, before = run(engine, work)
    assert closed == []
    assert len(before[2]) == 1  # type: ignore[arg-type]


def test_a_term_moved_ahead_before_it_came_is_not_closed(
    engine: AsyncEngine,
) -> None:
    async def work() -> tuple[list[UUID], tuple[object, ...]]:
        meeting_id = await meeting_at(engine, ahead(seconds=2))
        await update_meeting(engine, ALPHA, meeting_id, {"closes_at": ahead(days=1)})
        await asyncio.sleep(2.5)
        return await close_due(engine), await facts(engine, meeting_id)

    closed, found = run(engine, work)
    assert closed == []
    assert found == (None, None, [], 1)


def test_more_than_a_batch_is_closed_in_one_pass(engine: AsyncEngine) -> None:
    async def work() -> tuple[list[UUID], int, int]:
        await many_due(engine, 250)
        closed = await close_due(engine)
        return (
            closed,
            await count(
                engine, "SELECT count(*) FROM meetings WHERE closed_by = 'term'"
            ),
            await count(engine, "SELECT count(*) FROM events WHERE kind = 'closed'"),
        )

    closed, meetings, events = run(engine, work)
    assert len(closed) == len(set(closed)) == 250
    assert (meetings, events) == (250, 250)


def test_meetings_of_every_consumer_are_closed_each_as_its_own(
    engine: AsyncEngine,
) -> None:
    async def work() -> tuple[set[UUID], tuple[object, ...], tuple[object, ...]]:
        mine = await meeting_at(engine, ago(minutes=1), ALPHA)
        theirs = await meeting_at(engine, ago(minutes=2), BETA)
        closed = set(await close_due(engine))
        assert closed == {mine, theirs}
        return closed, await facts(engine, mine), await facts(engine, theirs)

    _, mine, theirs = run(engine, work)
    assert mine[2][0][2] == ALPHA  # type: ignore[index]
    assert theirs[2][0][2] == BETA  # type: ignore[index]


def test_each_closing_is_one_info_line_with_its_meeting(
    engine: AsyncEngine, caplog: pytest.LogCaptureFixture
) -> None:
    async def work() -> list[UUID]:
        await meeting_at(engine, ago(minutes=1), ALPHA)
        await meeting_at(engine, ago(minutes=2), BETA)
        return await close_due(engine)

    with caplog.at_level(logging.INFO, logger="app.store"):
        closed = run(engine, work)
    lines = [r for r in caplog.records if getattr(r, "event", "") == "term.closed"]
    assert sorted(r.ctx["meeting_id"] for r in lines) == sorted(  # type: ignore[attr-defined]
        str(m) for m in closed
    )
    assert len(lines) == 2
    assert {r.levelno for r in lines} == {logging.INFO}
    for line in lines:
        assert line.ctx["consumer_id"] in (ALPHA, BETA)  # type: ignore[attr-defined]
        assert line.ctx["consumer_id"] not in line.getMessage()  # type: ignore[attr-defined]


# -- beside the other closers and a second pass --------------------------------


def test_a_row_another_path_holds_is_left_to_it(engine: AsyncEngine) -> None:
    """``SKIP LOCKED``: the pass does not wait for a held meeting, closes the
    others; the holder -- here the host closing it -- closes it, one event."""
    when = ago(seconds=30)

    async def work() -> tuple[
        list[UUID], float, tuple[object, ...], tuple[object, ...]
    ]:
        held = await meeting_at(engine, ago(minutes=2))
        other = await meeting_at(engine, ago(minutes=1))
        async with engine.connect() as holder:
            await holder.begin()
            await lock_meeting(holder, held)
            started = time.monotonic()
            closed = await asyncio.wait_for(close_due(engine), timeout=10)
            took = time.monotonic() - started
            await _close_as(holder, held, "host", when)
            await holder.commit()
        assert closed == [other]
        return closed, took, await facts(engine, held), await facts(engine, other)

    _, took, held, other = run(engine, work)
    assert took < 5
    assert held[:2] == (when, "host")
    assert len(held[2]) == 1  # type: ignore[arg-type]
    assert other[1] == "term"


async def _close_as(
    conn: AsyncConnection, meeting_id: UUID, by: str, at: datetime
) -> None:
    """The writes of a close, on a connection that holds the meeting."""
    consumer = await conn.scalar(
        text("SELECT consumer_id FROM meetings WHERE id = :m"), {"m": meeting_id}
    )
    await store._close(conn, str(consumer), meeting_id, by, at)


def test_whoever_closes_first_is_the_closer(engine: AsyncEngine) -> None:
    """The pass first, then the host: the host finds it closed by term."""

    async def work() -> tuple[object, tuple[object, ...]]:
        meeting_id = await meeting_at(engine, ago(minutes=1))
        await close_due(engine)
        by_host = await close_meeting(engine, ALPHA, meeting_id, "host", ago(seconds=1))
        return by_host, await facts(engine, meeting_id)

    by_host, found = run(engine, work)
    assert by_host is not None
    assert by_host.closed_by == "term"  # type: ignore[attr-defined]
    assert found[1] == "term"
    assert len(found[2]) == 1  # type: ignore[arg-type]


def test_two_passes_at_once_close_each_meeting_once(engine: AsyncEngine) -> None:
    async def work() -> tuple[list[UUID], list[UUID], int]:
        await many_due(engine, 250)
        first, second = await asyncio.gather(close_due(engine), close_due(engine))
        events = await count(
            engine, "SELECT count(*) FROM events WHERE kind = 'closed'"
        )
        return first, second, events

    first, second, events = run(engine, work)
    assert not set(first) & set(second)
    assert len(first) + len(second) == 250
    assert events == 250


# -- errors -------------------------------------------------------------------


def test_an_error_on_one_meeting_spares_the_others(
    engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    real_close = store._close
    broken: dict[str, UUID] = {}

    async def failing(
        conn: AsyncConnection, consumer: str, meeting_id: UUID, by: str, at: datetime
    ) -> None:
        if meeting_id == broken.get("id"):
            # an error of the database, which aborts what it runs in
            await conn.execute(text("SELECT 1 / 0"))
        await real_close(conn, consumer, meeting_id, by, at)

    async def work() -> tuple[list[UUID], list[UUID], list[UUID], tuple[object, ...]]:
        ids = [await meeting_at(engine, ago(minutes=m)) for m in (3, 2, 1)]
        broken["id"] = ids[1]
        monkeypatch.setattr(store, "_close", failing)
        closed = await close_due(engine)
        left = await facts(engine, ids[1])
        monkeypatch.setattr(store, "_close", real_close)
        return ids, closed, await close_due(engine), left

    with caplog.at_level(logging.ERROR, logger="app.store"):
        ids, closed, later, left = run(engine, work)
    assert closed == [ids[0], ids[2]]
    assert left == (None, None, [], 1)
    assert later == [ids[1]]
    lines = [
        r for r in caplog.records if getattr(r, "event", "") == "term.close_failed"
    ]
    assert len(lines) == 1
    assert lines[0].ctx == {"meeting_id": str(ids[1])}  # type: ignore[attr-defined]
    assert lines[0].exc_info is not None


def test_a_pass_that_fails_is_written_and_the_loop_goes_on(
    unreachable_url: str, caplog: pytest.LogCaptureFixture
) -> None:
    async def go() -> asyncio.Task[None]:
        engine = make_engine(unreachable_url)
        task = asyncio.create_task(run_term_closing(engine, interval=0.05))
        await asyncio.sleep(0.5)
        alive = not task.done()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await engine.dispose()
        assert alive
        return task

    with caplog.at_level(logging.ERROR, logger="app.store"):
        task = asyncio.run(go())
    assert task.cancelled()
    failed = [
        r for r in caplog.records if getattr(r, "event", "") == "term.pass_failed"
    ]
    assert len(failed) >= 2


class Fatal(BaseException):
    """An end of the loop that is no ``Exception`` and no cancelling."""


def test_a_loop_that_dies_is_written(
    migrated_db: str,
    settings: Settings,
    keys_file: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def dying(engine: AsyncEngine, interval: float = 0) -> None:
        raise Fatal("planted")

    monkeypatch.setattr(app.main, "run_term_closing", dying)
    served = create_app(settings, migrated_db, keys_file)
    with caplog.at_level(logging.ERROR), TestClient(served):
        time.sleep(0.3)
    died = [r for r in caplog.records if getattr(r, "event", "") == "term.loop_died"]
    assert len(died) == 1
    assert "Fatal" in died[0].getMessage()


# -- the loop in the app --------------------------------------------------------


def _wait_closed(url: str, meeting_id: UUID, within: float) -> datetime | None:
    """Poll until the meeting is closed; the wall time it was seen closed."""
    deadline = time.monotonic() + within

    async def closed_at() -> object:
        engine = make_engine(url)
        try:
            async with engine.connect() as conn:
                return await conn.scalar(
                    text("SELECT closed_at FROM meetings WHERE id = :m"),
                    {"m": meeting_id},
                )
        finally:
            await engine.dispose()

    while time.monotonic() < deadline:
        if asyncio.run(closed_at()) is not None:
            return datetime.now(UTC)
        time.sleep(0.2)
    return None


def test_terms_that_came_while_the_app_was_down_close_at_its_start(
    migrated_db: str, settings: Settings, keys_file: Path, engine: AsyncEngine
) -> None:
    term = ago(hours=5)
    meeting_id = run(engine, lambda: meeting_at(engine, term))
    served = create_app(settings, migrated_db, keys_file)
    with TestClient(served):
        seen = _wait_closed(migrated_db, meeting_id, within=5)
    assert seen is not None
    found = run(engine, lambda: facts(engine, meeting_id))
    assert found[:2] == (term, "term")


def test_a_term_that_comes_while_the_app_runs_closes_within_the_bound(
    migrated_db: str, settings: Settings, keys_file: Path, engine: AsyncEngine
) -> None:
    """The bound of the delay, the real one: TERM_DELAY_BOUND_S after the term
    at most, with the real interval of the loop."""
    term = ahead(seconds=1)
    meeting_id = run(engine, lambda: meeting_at(engine, term))
    served = create_app(settings, migrated_db, keys_file)
    with TestClient(served):
        seen = _wait_closed(migrated_db, meeting_id, within=TERM_DELAY_BOUND_S + 5)
    assert seen is not None
    assert seen - term <= timedelta(seconds=TERM_DELAY_BOUND_S)
    found = run(engine, lambda: facts(engine, meeting_id))
    assert found[:2] == (term, "term")


def test_a_stop_in_the_middle_of_a_pass_rolls_its_batch_back(
    engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancelled while closing the second meeting of a batch: none of the
    batch is closed -- no meeting without its event; the next pass closes
    them all."""
    real_close = store._close
    reached = asyncio.Event()
    calls: list[UUID] = []

    async def slow(
        conn: AsyncConnection, consumer: str, meeting_id: UUID, by: str, at: datetime
    ) -> None:
        calls.append(meeting_id)
        await real_close(conn, consumer, meeting_id, by, at)
        if len(calls) == 2:
            reached.set()
            await asyncio.sleep(30)

    async def work() -> tuple[int, int, list[UUID]]:
        await many_due(engine, 3)
        monkeypatch.setattr(store, "_close", slow)
        task = asyncio.create_task(close_due(engine))
        await asyncio.wait_for(reached.wait(), timeout=10)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        monkeypatch.setattr(store, "_close", real_close)
        closed_now = await count(
            engine, "SELECT count(*) FROM meetings WHERE closed_at IS NOT NULL"
        )
        events_now = await count(engine, "SELECT count(*) FROM events")
        return closed_now, events_now, await close_due(engine)

    closed_now, events_now, later = run(engine, work)
    assert (closed_now, events_now) == (0, 0)
    assert len(later) == 3


def test_the_app_stops_its_loop_quietly(
    migrated_db: str,
    settings: Settings,
    keys_file: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    served = create_app(settings, migrated_db, keys_file)
    with caplog.at_level(logging.INFO), TestClient(served):
        time.sleep(0.3)
    events = [getattr(r, "event", "") for r in caplog.records]
    assert "app.started" in events
    assert "term.loop_died" not in events
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []
