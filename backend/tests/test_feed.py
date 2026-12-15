"""The feed of events (DM-177): ``GET /v1/events`` by API v1 5 -- the cursor,
``limit``, the long poll ``wait``; no event lost while other transactions
write; a consumer's own events only; what the feed does while a transaction
still running holds it back."""

import asyncio
import base64
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from starlette.types import ASGIApp

import app.api as feed_api
import app.store as store
from app.api import encode_cursor
from app.config import Settings
from app.database import make_engine
from app.main import create_app
from app.store import (
    MeetingParams,
    Movement,
    close_meeting,
    create_meeting,
    ensure_participant,
    record_event,
)
from tests.conftest import client_for, new_key

ALPHA, BETA = "alpha", "beta"
NOW = datetime.now(UTC).replace(microsecond=0)
START = encode_cursor((0, 0))
FIELDS = {
    "event_id",
    "kind",
    "meeting_id",
    "room_id",
    "participant_id",
    "at",
    "closed_by",
}


class Keys:
    def __init__(self, folder: Path) -> None:
        self.alpha, self.beta = new_key(), new_key()
        self.file = folder / "consumer_keys"
        self.file.write_text(f"alpha:{self.alpha}\nbeta:{self.beta}\n", "utf-8")


@pytest.fixture
def keys(tmp_path: Path) -> Keys:
    return Keys(tmp_path)


@pytest.fixture
def app(migrated_db: str, settings: Settings, keys: Keys) -> ASGIApp:
    return create_app(settings, migrated_db, keys.file)


@pytest.fixture
def client(app: ASGIApp) -> Iterator[TestClient]:
    yield from client_for(app)


@pytest.fixture
def alpha(keys: Keys) -> dict[str, str]:
    return {"Authorization": f"Bearer {keys.alpha}"}


@pytest.fixture
def beta(keys: Keys) -> dict[str, str]:
    return {"Authorization": f"Bearer {keys.beta}"}


class Room:
    """A meeting of a consumer, its main room and one participant in it."""

    def __init__(self, meeting_id: UUID, room_id: UUID, consumer: str) -> None:
        self.meeting_id, self.room_id, self.consumer = meeting_id, room_id, consumer


def go[T](url: str, work: Callable[[AsyncEngine], Awaitable[T]]) -> T:
    """``work`` on an engine of its own, in a loop of its own."""

    async def run() -> T:
        engine = make_engine(url)
        try:
            return await work(engine)
        finally:
            await engine.dispose()

    return asyncio.run(run())


async def a_room(engine: AsyncEngine, consumer: str) -> Room:
    meeting, _ = await create_meeting(
        engine,
        consumer,
        MeetingParams(max_participants=5, closes_at=NOW + timedelta(days=2)),
    )
    await ensure_participant(engine, consumer, meeting.id, "p-1", "participant")
    return Room(meeting.id, meeting.main_room_id, consumer)


async def moved(engine: AsyncEngine, room: Room, kind: Movement, key: str) -> int:
    written = await record_event(
        engine,
        room.consumer,
        room.meeting_id,
        kind,
        room.room_id,
        "p-1",
        NOW,
        key,
    )
    assert written is not None
    return written


def page(
    client: TestClient, headers: dict[str, str], **params: str
) -> dict[str, object]:
    response = client.get("/v1/events", params=params, headers=headers)
    assert response.status_code == 200, response.text
    body: dict[str, object] = response.json()
    assert set(body) == {"events", "cursor"}
    return body


def ids(body: dict[str, object]) -> list[str]:
    return [str(e["event_id"]) for e in body["events"]]  # type: ignore[attr-defined]


# -- the form --------------------------------------------------------------------


def test_an_empty_feed_gives_its_start_and_the_same_cursor(
    client: TestClient, alpha: dict[str, str]
) -> None:
    first = page(client, alpha)
    assert first == {"events": [], "cursor": START}
    assert page(client, alpha, after=START) == first


def test_the_events_and_their_fields(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    async def work(engine: AsyncEngine) -> tuple[Room, list[int]]:
        room = await a_room(engine, ALPHA)
        written = [
            await moved(engine, room, "entered", "e1"),
            await moved(engine, room, "left", "l1"),
        ]
        await close_meeting(engine, ALPHA, room.meeting_id, "consumer", NOW)
        return room, written

    room, written = go(migrated_db, work)
    body = page(client, alpha)
    events = body["events"]
    assert isinstance(events, list) and len(events) == 3
    for event in events:
        assert set(event) == FIELDS
        assert isinstance(event["event_id"], str)
        assert event["meeting_id"] == str(room.meeting_id)
    entered, left, closed = events
    assert [entered["event_id"], left["event_id"]] == [str(w) for w in written]
    assert (entered["kind"], left["kind"], closed["kind"]) == (
        "entered",
        "left",
        "closed",
    )
    for movement in (entered, left):
        assert movement["room_id"] == str(room.room_id)
        assert movement["participant_id"] == "p-1"
        assert movement["closed_by"] is None
        assert movement["at"].endswith("Z")
    assert (closed["room_id"], closed["participant_id"]) == (None, None)
    assert closed["closed_by"] == "consumer"
    assert page(client, alpha, after=str(body["cursor"])) == {
        "events": [],
        "cursor": body["cursor"],
    }


def test_pages_of_one_give_each_event_once(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    async def work(engine: AsyncEngine) -> list[int]:
        room = await a_room(engine, ALPHA)
        return [await moved(engine, room, "entered", f"e{i}") for i in range(4)]

    written = go(migrated_db, work)
    cursor, seen = START, []
    for _ in range(4):
        body = page(client, alpha, after=cursor, limit="1")
        seen += ids(body)
        assert body["cursor"] != cursor
        cursor = str(body["cursor"])
    assert seen == [str(w) for w in written]
    assert page(client, alpha, after=cursor, limit="1") == {
        "events": [],
        "cursor": cursor,
    }


def test_limit_by_default_and_at_most(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    async def work(engine: AsyncEngine) -> None:
        room = await a_room(engine, ALPHA)
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "INSERT INTO events (consumer_id, meeting_id, room_id,"
                    " participant_id, kind, at, key) SELECT 'alpha', :m, :r, 'p-1',"
                    " 'entered', now(), 'k' || g FROM generate_series(1, 520) g"
                ),
                {"m": room.meeting_id, "r": room.room_id},
            )

    go(migrated_db, work)
    assert len(ids(page(client, alpha))) == 100
    assert len(ids(page(client, alpha, limit="500"))) == 500
    assert len(ids(page(client, alpha, limit="1"))) == 1


def test_a_repeated_write_is_one_event_of_the_feed(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    async def work(engine: AsyncEngine) -> None:
        room = await a_room(engine, ALPHA)
        first = await moved(engine, room, "entered", "same")
        assert await moved(engine, room, "entered", "same") == first

    go(migrated_db, work)
    assert len(ids(page(client, alpha))) == 1


def _b64(raw: str) -> str:
    return base64.urlsafe_b64encode(raw.encode()).rstrip(b"=").decode()


INVALID = [
    ({"after": "!!"}, "after"),
    ({"after": _b64("a:b")}, "after"),
    ({"after": _b64("-1:0")}, "after"),
    ({"after": _b64("1:")}, "after"),
    ({"after": _b64("1:2:3")}, "after"),
    ({"after": _b64(f"{2**64}:0")}, "after"),
    ({"after": _b64(f"0:{2**63}")}, "after"),
    ({"after": START + "=="}, "after"),
    ({"after": ""}, "after"),
    ({"limit": "0"}, "limit"),
    ({"limit": "501"}, "limit"),
    ({"limit": "-1"}, "limit"),
    ({"limit": "1.5"}, "limit"),
    ({"limit": "abc"}, "limit"),
    ({"wait": "26"}, "wait"),
    ({"wait": "25.5"}, "wait"),
    ({"wait": "-1"}, "wait"),
    ({"wait": "1e1"}, "wait"),
    ({"wait": "x"}, "wait"),
    ({"aftr": START}, "aftr"),
    ({"limit": "1", "page": "2"}, "page"),
]


@pytest.mark.parametrize(("params", "field"), INVALID)
def test_a_query_out_of_form_is_422_with_its_field(
    client: TestClient, alpha: dict[str, str], params: dict[str, str], field: str
) -> None:
    response = client.get("/v1/events", params=params, headers=alpha)
    assert response.status_code == 422
    assert response.json() == {"error": {"code": "invalid", "field": field}}


def test_a_parameter_twice_is_422(client: TestClient, alpha: dict[str, str]) -> None:
    response = client.get("/v1/events?limit=1&limit=2", headers=alpha)
    assert response.json() == {"error": {"code": "invalid", "field": "limit"}}


def test_the_largest_cursor_and_a_fraction_of_wait_are_taken(
    client: TestClient, alpha: dict[str, str]
) -> None:
    last = encode_cursor((2**64 - 1, 2**63 - 1))
    assert page(client, alpha, after=last, wait="0.5") == {"events": [], "cursor": last}


def test_no_key_is_401(client: TestClient) -> None:
    response = client.get("/v1/events", params={"aftr": "x"})
    assert response.status_code == 401
    assert response.json() == {"error": {"code": "unauthorized"}}


def test_a_database_out_of_reach_is_503(
    unreachable_url: str, settings: Settings, keys: Keys
) -> None:
    served = create_app(settings, unreachable_url, keys.file)
    with TestClient(served) as client:
        response = client.get(
            "/v1/events", headers={"Authorization": f"Bearer {keys.alpha}"}
        )
    assert response.status_code == 503
    assert response.json() == {"error": {"code": "unavailable"}}


# -- isolation -------------------------------------------------------------------


def test_isolation_each_consumer_reads_its_own_events_only(
    client: TestClient,
    alpha: dict[str, str],
    beta: dict[str, str],
    migrated_db: str,
) -> None:
    async def work(engine: AsyncEngine) -> tuple[list[int], list[int]]:
        mine, theirs = await a_room(engine, ALPHA), await a_room(engine, BETA)
        a, b = [], []
        for i in range(3):
            a.append(await moved(engine, mine, "entered", f"a{i}"))
            b.append(await moved(engine, theirs, "entered", f"b{i}"))
        return a, b

    a, b = go(migrated_db, work)
    alphas, betas = page(client, alpha), page(client, beta)
    assert ids(alphas) == [str(x) for x in a]
    assert ids(betas) == [str(x) for x in b]
    from_theirs = page(client, alpha, after=str(betas["cursor"]))
    assert not set(ids(from_theirs)) & {str(x) for x in b}
    assert page(client, beta, after=START, limit="500")["events"] == betas["events"]


# -- no event lost (par0 8) ------------------------------------------------------


async def _write_open(conn: AsyncConnection, room: Room, key: str) -> int:
    found = await conn.scalar(
        text(
            "INSERT INTO events (consumer_id, meeting_id, room_id, participant_id,"
            " kind, at, key) VALUES (:c, :m, :r, 'p-1', 'entered', now(), :k)"
            " RETURNING id"
        ),
        {"c": room.consumer, "m": room.meeting_id, "r": room.room_id, "k": key},
    )
    return int(found)


def test_an_event_of_a_transaction_still_open_holds_back_the_later_ones(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    """T1 takes its transaction id first and writes last; T2 takes a later id,
    writes and commits first. The feed gives neither while T1 is open -- T2
    would else be passed and T1 lost behind the cursor -- then both, T1 first
    (by its transaction, though its event id is the larger), and the same
    again from the same cursor."""
    room = go(migrated_db, lambda engine: a_room(engine, ALPHA))
    holder_engine = make_engine(migrated_db)
    loop = asyncio.new_event_loop()
    try:
        holder = loop.run_until_complete(holder_engine.connect())
        loop.run_until_complete(holder.begin())
        loop.run_until_complete(holder.scalar(text("SELECT pg_current_xact_id()")))

        async def t2(engine: AsyncEngine) -> int:
            async with engine.begin() as conn:
                return await _write_open(conn, room, "t2")

        second = go(migrated_db, t2)
        first = loop.run_until_complete(_write_open(holder, room, "t1"))
        assert first > second
        held = page(client, alpha)
        assert held == {"events": [], "cursor": START}
        loop.run_until_complete(holder.commit())
        loop.run_until_complete(holder.close())
    finally:
        loop.run_until_complete(holder_engine.dispose())
        loop.close()
    both = page(client, alpha)
    assert ids(both) == [str(first), str(second)]
    assert page(client, alpha) == both
    assert page(client, alpha, after=START) == both


# -- the long poll ---------------------------------------------------------------


def test_a_wait_without_events_ends_in_time_with_the_same_cursor(
    client: TestClient, alpha: dict[str, str]
) -> None:
    started = time.monotonic()
    body = page(client, alpha, wait="2")
    took = time.monotonic() - started
    assert body == {"events": [], "cursor": START}
    assert 1.9 <= took <= 3.5


def test_an_event_during_the_wait_is_given_before_the_wait_ends(
    app: ASGIApp, alpha: dict[str, str], migrated_db: str
) -> None:
    room = go(migrated_db, lambda engine: a_room(engine, ALPHA))

    async def run() -> tuple[httpx.Response, float, int]:
        engine = make_engine(migrated_db)
        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://m") as c:
                started = time.monotonic()
                waiting = asyncio.create_task(
                    c.get("/v1/events", params={"wait": "6"}, headers=alpha)
                )
                await asyncio.sleep(1.0)
                written = await moved(engine, room, "entered", "during")
                response = await waiting
                return response, time.monotonic() - started, written
        finally:
            await engine.dispose()

    response, took, written = asyncio.run(run())
    assert response.status_code == 200
    assert ids(response.json()) == [str(written)]
    assert took < 4.0


# The watcher counts sessions of this database, but itself and the test's own
# control, whose transaction is older than this: a read of the feed is one
# short transaction (milliseconds), a transaction kept across the wait grows
# to its whole length -- in any state, active or idle.
OLD_TX_S = 1.0
OLD_TRANSACTIONS = text(
    """
    SELECT
      count(*) FILTER (WHERE pid <> :control),
      count(*) FILTER (WHERE pid = :control)
    FROM pg_stat_activity
    WHERE datname = current_database() AND pid <> pg_backend_pid()
      AND backend_type = 'client backend'
      AND now() - xact_start > make_interval(secs => :old)
    """
)


def test_a_wait_keeps_no_transaction_across_its_reads(
    app: ASGIApp,
    alpha: dict[str, str],
    migrated_db: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A long poll keeps no transaction across its reads: each read is a
    transaction of its own, and none lives as long as a second.

    Replaced by DM-318: the test before counted sessions ``idle in
    transaction`` and required none. That is false of a lawful read: the
    reads of one pass are one short transaction, idle between its queries,
    and the watcher -- on the same asyncio loop as the app -- now and then
    got its turn in exactly that gap (about 1 run in 5). What tells a pass
    from a transaction kept across the wait is its age (``xact_start``), in
    any state: milliseconds against seconds.

    What shows the watcher is not blind: the test's own control transaction,
    opened before the request and kept to its end, is seen older than the
    threshold by the same query; a sample comes 1.25 s or later after the
    start; the request answers 200, empty, no sooner than ``wait``; the app
    read at least 3 times. Passes are pauses + 1: in 2.5 s with pauses of
    0.5 s, 3 passes hold while one pass lasts up to about 0.75 s; 5 would
    hold only up to about 0.2 s -- a count the speed of CI would decide.
    """
    wait = 2.5
    passes: list[int] = []
    real_feed = store.feed  # the one app.api imported by name

    async def counted(*args: object, **kwargs: object) -> object:
        passes.append(1)
        return await real_feed(*args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(feed_api, "feed", counted)

    async def run() -> tuple[httpx.Response, float, list[tuple[float, int, int]]]:
        engine = make_engine(migrated_db)
        transport = httpx.ASGITransport(app=app)
        samples: list[tuple[float, int, int]] = []
        try:
            async with (
                engine.connect() as control,
                httpx.AsyncClient(transport=transport, base_url="http://m") as c,
            ):
                await control.begin()
                await control.execute(text("SELECT 1"))
                raw = await control.get_raw_connection()
                control_pid = raw.driver_connection.get_server_pid()  # type: ignore[union-attr]
                started = time.monotonic()
                waiting = asyncio.create_task(
                    c.get("/v1/events", params={"wait": str(wait)}, headers=alpha)
                )
                while not waiting.done():
                    await asyncio.sleep(0.25)
                    async with engine.connect() as watcher:
                        others, mine = (
                            await watcher.execute(
                                OLD_TRANSACTIONS,
                                {"control": control_pid, "old": OLD_TX_S},
                            )
                        ).one()
                    samples.append((time.monotonic() - started, int(others), int(mine)))
                response = await waiting
                took = time.monotonic() - started
                await control.rollback()
        finally:
            await engine.dispose()
        return response, took, samples

    response, took, samples = asyncio.run(run())
    assert response.status_code == 200
    assert response.json() == {"events": [], "cursor": START}
    assert took >= wait
    assert len(passes) >= 3
    assert any(at >= 1.25 for at, _, _ in samples)
    assert any(mine == 1 for _, _, mine in samples)
    assert [others for _, others, _ in samples if others] == []


# -- a feed held back ------------------------------------------------------------


def _held_lines(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    return [r for r in caplog.records if getattr(r, "event", "") == "events.feed_held"]


def test_a_feed_held_back_writes_one_line_with_its_holder(
    client: TestClient,
    alpha: dict[str, str],
    migrated_db: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    room = go(migrated_db, lambda engine: a_room(engine, ALPHA))
    holder_engine = make_engine(migrated_db)
    loop = asyncio.new_event_loop()
    try:
        holder = loop.run_until_complete(holder_engine.connect())
        loop.run_until_complete(holder.begin())
        loop.run_until_complete(holder.scalar(text("SELECT pg_current_xact_id()")))
        raw = loop.run_until_complete(holder.get_raw_connection())
        pid = raw.driver_connection.get_server_pid()  # type: ignore[union-attr]
        written = go(migrated_db, lambda e: moved(e, room, "entered", "held"))
        with caplog.at_level(logging.WARNING, logger="app.api"):
            held = page(client, alpha, wait="1.2")
        lines = _held_lines(caplog)
        loop.run_until_complete(holder.rollback())
        loop.run_until_complete(holder.close())
    finally:
        loop.run_until_complete(holder_engine.dispose())
        loop.close()
    assert held == {"events": [], "cursor": START}
    assert len(lines) == 1
    ctx = lines[0].ctx  # type: ignore[attr-defined]
    assert ctx["consumer_id"] == ALPHA
    assert ctx["holder_seen"] is True
    assert ctx["holder_pid"] == pid
    assert ctx["holder_age_s"] >= 0
    assert ids(page(client, alpha)) == [str(written)]


def test_a_holder_out_of_sight_is_written_as_not_seen(
    client: TestClient,
    alpha: dict[str, str],
    migrated_db: str,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A holder of another role is not shown to meet's role: the line is
    written all the same, its holder ``not seen``."""

    async def unseen(conn: AsyncConnection) -> None:
        return None

    monkeypatch.setattr(store, "oldest_writer", unseen)
    room = go(migrated_db, lambda engine: a_room(engine, ALPHA))
    holder_engine = make_engine(migrated_db)
    loop = asyncio.new_event_loop()
    try:
        holder = loop.run_until_complete(holder_engine.connect())
        loop.run_until_complete(holder.begin())
        loop.run_until_complete(holder.scalar(text("SELECT pg_current_xact_id()")))
        go(migrated_db, lambda e: moved(e, room, "entered", "held"))
        with caplog.at_level(logging.WARNING, logger="app.api"):
            page(client, alpha)
        lines = _held_lines(caplog)
        loop.run_until_complete(holder.rollback())
        loop.run_until_complete(holder.close())
    finally:
        loop.run_until_complete(holder_engine.dispose())
        loop.close()
    assert len(lines) == 1
    ctx = lines[0].ctx  # type: ignore[attr-defined]
    assert (ctx["holder_seen"], ctx["holder_pid"], ctx["holder_age_s"]) == (
        False,
        None,
        None,
    )


def test_a_feed_not_held_writes_no_line(
    client: TestClient,
    alpha: dict[str, str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="app.api"):
        page(client, alpha)
        page(client, alpha, after=encode_cursor((1, 1)))
    assert _held_lines(caplog) == []


def test_the_apps_connections_end_an_idle_transaction(migrated_db: str) -> None:
    async def work(engine: AsyncEngine) -> object:
        async with engine.connect() as conn:
            return await conn.scalar(text("SHOW idle_in_transaction_session_timeout"))

    assert go(migrated_db, work) == "1min"


def test_a_meeting_of_another_is_not_in_the_feed_by_its_id(
    client: TestClient, beta: dict[str, str], migrated_db: str
) -> None:
    async def work(engine: AsyncEngine) -> None:
        room = await a_room(engine, ALPHA)
        await moved(engine, room, "entered", "e1")

    go(migrated_db, work)
    assert page(client, beta) == {"events": [], "cursor": START}


def test_transactions_are_ordered_as_numbers_not_as_text(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    """Transaction 10**k - 1 comes before 10**k -- as text it would not. Both
    are past ids of this cluster: the largest power of ten below its xmin, so
    the test is the same on a young cluster and an old one."""

    async def work(engine: AsyncEngine) -> tuple[int, int]:
        room = await a_room(engine, ALPHA)
        written = []
        async with engine.begin() as conn:
            xmin = int(
                await conn.scalar(
                    text("SELECT pg_snapshot_xmin(pg_current_snapshot())::text")
                )
            )
            power = 10 ** (len(str(xmin)) - 1)
            if power >= xmin:
                power //= 10
            assert power >= 10
            for tx, key in ((power, "later"), (power - 1, "earlier")):
                written.append(
                    int(
                        await conn.scalar(
                            text(
                                "INSERT INTO events (tx, consumer_id, meeting_id,"
                                " room_id, participant_id, kind, at, key) VALUES"
                                " (CAST(:tx AS xid8), 'alpha', :m, :r, 'p-1',"
                                " 'entered', now(), :k) RETURNING id"
                            ),
                            {
                                "tx": tx,
                                "m": room.meeting_id,
                                "r": room.room_id,
                                "k": key,
                            },
                        )
                    )
                )
        return written[1], written[0]

    earlier, later = go(migrated_db, work)
    assert ids(page(client, alpha)) == [str(earlier), str(later)]


def test_isolation_events_held_back_of_another_write_no_line(
    client: TestClient,
    alpha: dict[str, str],
    migrated_db: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """beta's event held back by an open transaction is nothing to alpha's
    feed: no line of a feed held."""
    room = go(migrated_db, lambda engine: a_room(engine, BETA))
    holder_engine = make_engine(migrated_db)
    loop = asyncio.new_event_loop()
    try:
        holder = loop.run_until_complete(holder_engine.connect())
        loop.run_until_complete(holder.begin())
        loop.run_until_complete(holder.scalar(text("SELECT pg_current_xact_id()")))
        go(migrated_db, lambda e: moved(e, room, "entered", "held"))
        with caplog.at_level(logging.WARNING, logger="app.api"):
            body = page(client, alpha)
        lines = _held_lines(caplog)
        loop.run_until_complete(holder.rollback())
        loop.run_until_complete(holder.close())
    finally:
        loop.run_until_complete(holder_engine.dispose())
        loop.close()
    assert body == {"events": [], "cursor": START}
    assert lines == []
