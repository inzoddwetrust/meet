"""prosody -> app (DM-179): the internal path refused to everyone but prosody
from inside the stack; the reservation of a conference; movements of people
written once into the feed; destroyed rooms -- the host's end, the empty room,
the term. The public route ``api`` opens only ``/v1/``."""

import asyncio
import logging
from collections.abc import Awaitable, Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode
from uuid import UUID, uuid4

import pytest
import yaml
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp

from app.config import Settings
from app.database import make_engine
from app.main import create_app
from app.store import (
    TERMINATED,
    MeetingParams,
    close_meeting,
    create_meeting,
    ensure_participant,
    issue_entry,
)
from tests.conftest import client_for, new_key

ALPHA, BETA = "alpha", "beta"
ROOT = Path(__file__).resolve().parents[2]
NOW = datetime.now(UTC).replace(microsecond=0)


@pytest.fixture
def keys_file(tmp_path: Path) -> Path:
    file = tmp_path / "consumer_keys"
    file.write_text(f"alpha:{new_key()}\nbeta:{new_key()}\n", "utf-8")
    return file


@pytest.fixture
def app(migrated_db: str, settings: Settings, keys_file: Path) -> ASGIApp:
    return create_app(settings, migrated_db, keys_file)


@pytest.fixture
def client(app: ASGIApp) -> Iterator[TestClient]:
    yield from client_for(app)


@pytest.fixture
def inside(settings: Settings) -> dict[str, str]:
    """The header prosody calls with."""
    return {"X-Meet-Prosody": settings.prosody_secret.get_secret_value()}


def go[T](url: str, work: Callable[[AsyncEngine], Awaitable[T]]) -> T:
    """``work`` on an engine of its own, in a loop of its own."""

    async def run() -> T:
        engine = make_engine(url)
        try:
            return await work(engine)
        finally:
            await engine.dispose()

    return asyncio.run(run())


class Made:
    def __init__(self, meeting_id: UUID, room_id: UUID) -> None:
        self.meeting_id, self.room_id = meeting_id, room_id


def a_meeting(
    url: str,
    consumer: str = ALPHA,
    closes_at: datetime | None = None,
    entry: tuple[datetime | None, datetime | None] = (None, None),
    people: tuple[str, ...] = ("p-1",),
) -> Made:
    """A meeting and the people meet issued an entry to (the participant rows)."""

    async def work(engine: AsyncEngine) -> Made:
        meeting, _ = await create_meeting(
            engine,
            consumer,
            MeetingParams(
                max_participants=5,
                closes_at=closes_at or NOW + timedelta(days=2),
                host_entry_from=entry[0],
                participant_entry_from=entry[1],
            ),
        )
        for person in people:
            # the row an entry wrote -- before the meeting closed or opened
            await ensure_participant(
                engine, consumer, meeting.id, person, "participant"
            )
        return Made(meeting.id, meeting.main_room_id)

    return go(url, work)


def count(url: str, statement: str) -> int:
    async def work(engine: AsyncEngine) -> int:
        async with engine.connect() as conn:
            return int(await conn.scalar(text(statement)) or 0)

    return go(url, work)


def reserve(client: TestClient, headers: dict[str, str], name: str) -> object:
    return client.post(
        "/internal/prosody/conference",
        content=urlencode(
            {
                "name": name,
                "start_time": "2026-12-14T10:00:00.000Z",
                "mail_owner": "o@x",
            }
        ),
        headers={**headers, "content-type": "application/x-www-form-urlencoded"},
    )


def movement(
    room: UUID | str, main: UUID | str, kind: str = "entered", key: str = "k-1"
) -> dict[str, str]:
    return {
        "kind": kind,
        "room": str(room),
        "main_room": str(main),
        "participant_id": "p-1",
        "at": "2026-12-14T10:00:00.250Z",
        "key": key,
    }


# -- refused to all but prosody from inside ---------------------------------------


ROUTES = [
    ("POST", "/internal/prosody/conference"),
    ("DELETE", "/internal/prosody/conference/x"),
    ("POST", "/internal/prosody/events"),
    ("POST", "/internal/prosody/destroyed"),
]


@pytest.mark.parametrize(("method", "path"), ROUTES)
@pytest.mark.parametrize("who", ["no secret", "another secret", "through the edge"])
def test_the_internal_path_is_404_to_any_other_caller(
    client: TestClient,
    inside: dict[str, str],
    migrated_db: str,
    method: str,
    path: str,
    who: str,
) -> None:
    headers = {
        "no secret": {},
        "another secret": {"X-Meet-Prosody": new_key()},
        "through the edge": {**inside, "X-Forwarded-For": "203.0.113.7"},
    }[who]
    made = a_meeting(migrated_db)
    for body in (b"{", b"name=" + str(made.room_id).encode()):
        response = client.request(method, path, content=body, headers=headers)
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "not_found"}}
    assert count(migrated_db, "SELECT count(*) FROM events") == 0


def test_the_secret_is_never_logged(
    client: TestClient,
    inside: dict[str, str],
    migrated_db: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    made = a_meeting(migrated_db)
    with caplog.at_level(logging.DEBUG):
        reserve(client, inside, str(made.room_id))
        client.post(
            "/internal/prosody/events",
            json=movement(made.room_id, made.room_id),
            headers=inside,
        )
        client.post(
            "/internal/prosody/events", json=movement("x", made.room_id), headers=inside
        )
    assert caplog.records
    logged = "\n".join(r.getMessage() + repr(r.__dict__) for r in caplog.records)
    assert inside["X-Meet-Prosody"] not in logged


# -- the reservation -----------------------------------------------------------------


def test_an_open_meeting_is_reserved_until_its_term(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    term = NOW + timedelta(hours=3)
    made = a_meeting(migrated_db, closes_at=term)
    response = reserve(client, inside, str(made.room_id))
    assert response.status_code == 200  # type: ignore[attr-defined]
    body = response.json()  # type: ignore[attr-defined]
    assert set(body) == {"id", "name", "mail_owner", "start_time", "duration"}
    assert body["id"] == body["name"] == str(made.room_id)
    assert (body["mail_owner"], body["start_time"]) == (
        "o@x",
        "2026-12-14T10:00:00.000Z",
    )
    expected = (term - datetime.now(UTC)).total_seconds()
    assert isinstance(body["duration"], int)
    assert expected - 5 <= body["duration"] <= expected + 5


def test_a_closed_meeting_is_refused_closed(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    made = a_meeting(migrated_db)
    go(migrated_db, lambda e: close_meeting(e, ALPHA, made.meeting_id, "consumer", NOW))
    response = reserve(client, inside, str(made.room_id))
    assert response.status_code == 409  # type: ignore[attr-defined]
    assert response.json() == {"message": "closed"}  # type: ignore[attr-defined]


def test_a_meeting_whose_term_has_come_is_closed_by_term_and_refused(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    term = NOW - timedelta(minutes=5)
    made = a_meeting(migrated_db, closes_at=term)
    response = reserve(client, inside, str(made.room_id))
    assert response.status_code == 409  # type: ignore[attr-defined]
    assert response.json() == {"message": "closed"}  # type: ignore[attr-defined]
    assert (
        count(
            migrated_db,
            "SELECT count(*) FROM meetings"
            " WHERE closed_by = 'term' AND closed_at = closes_at",
        )
        == 1
    )
    assert count(migrated_db, "SELECT count(*) FROM events WHERE kind = 'closed'") == 1


@pytest.mark.parametrize(
    ("entry", "status"),
    [
        ((timedelta(hours=1), timedelta(hours=2)), 409),
        ((timedelta(hours=1), None), 200),
        ((None, timedelta(hours=1)), 200),
        ((timedelta(hours=1), timedelta(minutes=-5)), 200),
    ],
)
def test_too_early_only_when_no_role_may_enter_yet(
    client: TestClient,
    inside: dict[str, str],
    migrated_db: str,
    entry: tuple[timedelta | None, timedelta | None],
    status: int,
) -> None:
    host, participant = (None if d is None else NOW + d for d in entry)
    made = a_meeting(migrated_db, entry=(host, participant))
    response = reserve(client, inside, str(made.room_id))
    assert response.status_code == status  # type: ignore[attr-defined]
    if status == 409:
        assert response.json() == {"message": "too_early"}  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "name", ["__jicofo-health-check-1", "not-a-room", str(uuid4())]
)
def test_a_room_of_no_meeting_is_not_found(
    client: TestClient, inside: dict[str, str], name: str
) -> None:
    response = reserve(client, inside, name)
    assert response.status_code == 404  # type: ignore[attr-defined]
    assert response.json() == {"message": "not_found"}  # type: ignore[attr-defined]


def test_a_breakout_room_is_no_main_room_to_reserve(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    made = a_meeting(migrated_db)
    breakout = uuid4()
    client.post(
        "/internal/prosody/events",
        json=movement(breakout, made.room_id),
        headers=inside,
    )
    assert reserve(client, inside, str(breakout)).status_code == 404  # type: ignore[attr-defined]


def test_the_end_of_a_reservation_changes_nothing(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    made = a_meeting(migrated_db)
    response = client.delete(
        f"/internal/prosody/conference/{made.room_id}", headers=inside
    )
    assert (response.status_code, response.json()) == (200, {})
    assert (
        count(migrated_db, "SELECT count(*) FROM meetings WHERE closed_at IS NULL") == 1
    )


# -- movements ------------------------------------------------------------------------


def _feed(migrated_db: str, consumer: str) -> list[tuple[str, str, str]]:
    async def work(engine: AsyncEngine) -> list[tuple[str, str, str]]:
        async with engine.connect() as conn:
            found = await conn.execute(
                text(
                    "SELECT kind, room_id::text, participant_id FROM events"
                    " WHERE consumer_id = :c ORDER BY id"
                ),
                {"c": consumer},
            )
            return [(r[0], r[1], r[2]) for r in found]

    return go(migrated_db, work)


def test_a_movement_is_written_once_into_its_consumers_feed(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    made = a_meeting(migrated_db)
    a_meeting(migrated_db, consumer=BETA)
    first = client.post(
        "/internal/prosody/events",
        json=movement(made.room_id, made.room_id),
        headers=inside,
    )
    again = client.post(
        "/internal/prosody/events",
        json=movement(made.room_id, made.room_id),
        headers=inside,
    )
    assert first.status_code == again.status_code == 200
    assert first.json() == again.json()
    assert _feed(migrated_db, ALPHA) == [("entered", str(made.room_id), "p-1")]
    assert _feed(migrated_db, BETA) == []


def test_a_breakout_room_is_a_room_of_the_meeting_at_its_first_event(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    made = a_meeting(migrated_db)
    breakout = uuid4()
    for kind, room, key in (
        ("left", made.room_id, "l-main"),
        ("entered", breakout, "e-br"),
        ("left", breakout, "l-br"),
        ("entered", made.room_id, "e-main"),
    ):
        response = client.post(
            "/internal/prosody/events",
            json=movement(room, made.room_id, kind, key),
            headers=inside,
        )
        assert response.status_code == 200, response.text
    assert (
        count(
            migrated_db,
            # ids made by the test itself: uuid4 and the store's
            f"SELECT count(*) FROM rooms WHERE id = '{breakout}' AND NOT is_main"  # noqa: S608
            f" AND meeting_id = '{made.meeting_id}'",
        )
        == 1
    )
    assert [e[:2] for e in _feed(migrated_db, ALPHA)] == [
        ("left", str(made.room_id)),
        ("entered", str(breakout)),
        ("left", str(breakout)),
        ("entered", str(made.room_id)),
    ]


def test_a_new_breakout_room_of_a_closed_meeting_is_refused(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    made = a_meeting(migrated_db, closes_at=NOW - timedelta(minutes=1))
    response = client.post(
        "/internal/prosody/events", json=movement(uuid4(), made.room_id), headers=inside
    )
    assert response.status_code == 409
    assert response.json()["error"]["code"] == "closed"
    assert response.json()["error"]["closed_by"] == "term"
    assert count(migrated_db, "SELECT count(*) FROM rooms") == 1


def test_a_room_of_another_meeting_or_no_main_room_is_not_found(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    mine, theirs = a_meeting(migrated_db), a_meeting(migrated_db, consumer=BETA)
    for body in (
        movement(theirs.room_id, mine.room_id),
        movement(mine.room_id, uuid4()),
    ):
        response = client.post("/internal/prosody/events", json=body, headers=inside)
        assert response.status_code == 404
    assert count(migrated_db, "SELECT count(*) FROM events") == 0


def test_a_room_that_is_no_uuid_is_422_and_a_line(
    client: TestClient,
    inside: dict[str, str],
    migrated_db: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    made = a_meeting(migrated_db)
    with caplog.at_level(logging.ERROR, logger="app.internal"):
        response = client.post(
            "/internal/prosody/events",
            json=movement("room-x", made.room_id),
            headers=inside,
        )
    assert response.status_code == 422
    assert response.json() == {"error": {"code": "invalid", "field": "room"}}
    assert [
        r for r in caplog.records if getattr(r, "event", "") == "prosody.room_unread"
    ]


def test_a_person_meet_never_let_in_is_no_fact(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    made = a_meeting(migrated_db, people=())
    response = client.post(
        "/internal/prosody/events",
        json=movement(made.room_id, made.room_id),
        headers=inside,
    )
    assert response.status_code == 409
    assert response.json() == {"error": {"code": "unknown_participant"}}
    assert count(migrated_db, "SELECT count(*) FROM events") == 0


@pytest.mark.parametrize(
    "change",
    [{"kind": "joined"}, {"at": "2026-12-14T10:00:00"}, {"key": ""}, {"surplus": 1}],
)
def test_a_movement_out_of_form_is_422(
    client: TestClient,
    inside: dict[str, str],
    migrated_db: str,
    change: dict[str, object],
) -> None:
    made = a_meeting(migrated_db)
    response = client.post(
        "/internal/prosody/events",
        json={**movement(made.room_id, made.room_id), **change},
        headers=inside,
    )
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid"


# -- destroyed rooms ------------------------------------------------------------------


def destroyed(
    client: TestClient, inside: dict[str, str], room: UUID, reason: str | None
) -> object:
    return client.post(
        "/internal/prosody/destroyed",
        json={"room": str(room), "reason": reason, "at": "2026-12-14T11:00:00Z"},
        headers=inside,
    )


def test_the_host_ending_an_open_meeting_closes_it_by_host(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    made = a_meeting(migrated_db)
    response = destroyed(client, inside, made.room_id, TERMINATED)
    assert response.status_code == 200  # type: ignore[attr-defined]
    assert response.json()["closed_by"] == "host"  # type: ignore[attr-defined]
    assert _feed(migrated_db, ALPHA) == [("closed", None, None)]  # type: ignore[comparison-overlap]


def test_the_end_of_a_closed_meeting_changes_nothing(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    made = a_meeting(migrated_db)
    go(migrated_db, lambda e: close_meeting(e, ALPHA, made.meeting_id, "consumer", NOW))
    response = destroyed(client, inside, made.room_id, TERMINATED)
    assert response.json()["closed_by"] == "consumer"  # type: ignore[attr-defined]
    assert count(migrated_db, "SELECT count(*) FROM events WHERE kind = 'closed'") == 1


def test_an_emptied_room_closes_nothing_and_lets_in_again(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    made = a_meeting(migrated_db)
    response = destroyed(client, inside, made.room_id, None)
    assert response.json() == {"closed_at": None, "closed_by": None}  # type: ignore[attr-defined]

    async def again(engine: AsyncEngine) -> UUID | None:
        return await issue_entry(engine, ALPHA, made.meeting_id, "p-2", "participant")

    assert go(migrated_db, again) == made.room_id
    assert reserve(client, inside, str(made.room_id)).status_code == 200  # type: ignore[attr-defined]


def test_a_room_out_of_its_term_is_closed_by_term(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    term = NOW - timedelta(seconds=30)
    made = a_meeting(migrated_db, closes_at=term)
    response = destroyed(
        client, inside, made.room_id, "Scheduled conference duration exceeded."
    )
    assert response.json()["closed_by"] == "term"  # type: ignore[attr-defined]


def test_a_breakout_room_destroyed_closes_nothing(
    client: TestClient, inside: dict[str, str], migrated_db: str
) -> None:
    made = a_meeting(migrated_db)
    breakout = uuid4()
    client.post(
        "/internal/prosody/events",
        json=movement(breakout, made.room_id),
        headers=inside,
    )
    response = destroyed(client, inside, breakout, TERMINATED)
    assert response.json() == {"closed_at": None, "closed_by": None}  # type: ignore[attr-defined]
    assert (
        count(migrated_db, "SELECT count(*) FROM meetings WHERE closed_at IS NULL") == 1
    )


# -- the public route ------------------------------------------------------------------


def test_the_public_route_api_opens_only_v1() -> None:
    """pridem check does not tell a route ``only`` from one without: this
    test holds it (the gate's answer of DM-179)."""
    primer = yaml.safe_load((ROOT / "primer.yaml").read_text("utf-8"))
    api = primer["host"]["routes"]["api"]
    assert api == {"to": "app:8000", "only": True, "paths": {"/v1/": {}}}
    assert not any(path.startswith("/internal") for path in api["paths"])


# -- FIX of DM-179 ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "reasons", [(None, TERMINATED), (TERMINATED, None), (TERMINATED, TERMINATED)]
)
def test_a_main_room_destroyed_twice_closes_by_its_terminated_end_only(
    client: TestClient,
    inside: dict[str, str],
    migrated_db: str,
    reasons: tuple[str | None, str | None],
) -> None:
    """Added by the FIX: prosody may tell the end of one room twice, without a
    reason (the clean-up of an empty room) and with one, in either order. The
    host's end closes the meeting whichever comes first; the empty one never
    does; the closing is one event."""
    made = a_meeting(migrated_db)
    for reason in reasons:
        assert destroyed(client, inside, made.room_id, reason).status_code == 200  # type: ignore[attr-defined]
    assert (
        count(migrated_db, "SELECT count(*) FROM meetings WHERE closed_by = 'host'")
        == 1
    )
    assert count(migrated_db, "SELECT count(*) FROM events WHERE kind = 'closed'") == 1


def test_a_destroyed_room_is_one_info_line(
    client: TestClient,
    inside: dict[str, str],
    migrated_db: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Added by the FIX: which room, Jitsi's reason, whether it closed --
    what the report of a red stack job lacked; no secret in it."""
    made = a_meeting(migrated_db)
    with caplog.at_level(logging.INFO, logger="app.internal"):
        destroyed(client, inside, made.room_id, None)
        destroyed(client, inside, made.room_id, TERMINATED)
    lines = [
        r for r in caplog.records if getattr(r, "event", "") == "prosody.room_destroyed"
    ]
    assert [r.ctx for r in lines] == [  # type: ignore[attr-defined]
        {
            "room": str(made.room_id),
            "reason": None,
            "main_room": True,
            "closed_by": None,
        },
        {
            "room": str(made.room_id),
            "reason": TERMINATED,
            "main_room": True,
            "closed_by": "host",
        },
    ]
    assert all(inside["X-Meet-Prosody"] not in repr(r.__dict__) for r in lines)
