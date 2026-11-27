"""API v1 -- meetings (DM-175): the key, the one error body, every code these
endpoints give with its facts and no write beside it (par0 6.3), isolation on
every path (par0 6.2), the races with closing (par0 8), and the meeting whose
term has come closed when it is touched (the gate's answer, item 12)."""

import asyncio
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.types import ASGIApp

from app.api import instant
from app.config import Settings
from app.database import make_engine
from app.main import create_app
from app.store import MeetingParams, close_meeting, create_meeting
from tests.conftest import client_for, new_key
from tests.test_store import count, lock_meeting

ALPHA, BETA = "alpha", "beta"
FIELDS = {
    "id",
    "created_at",
    "closes_at",
    "max_participants",
    "wait_for_host",
    "host_entry_from",
    "participant_entry_from",
    "closed_at",
    "closed_by",
    "main_room_id",
}
LOCK_WAIT_S = 10.0


def later(**delta: float) -> str:
    return instant(datetime.now(UTC) + timedelta(**delta))


def body(**extra: object) -> dict[str, object]:
    return {"closes_at": later(days=2), "max_participants": 3, **extra}


class Keys:
    """Keys made at run time: alpha's current and next, beta's."""

    def __init__(self, folder: Path) -> None:
        self.alpha, self.alpha_next, self.beta = new_key(), new_key(), new_key()
        self.file = folder / "consumer_keys"
        self.file.write_text(
            f"alpha:{self.alpha}\nalpha:{self.alpha_next}\nbeta:{self.beta}\n",
            encoding="utf-8",
        )


def bearer(key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {key}"}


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
    return bearer(keys.alpha)


@pytest.fixture
def beta(keys: Keys) -> dict[str, str]:
    return bearer(keys.beta)


def rows(url: str, table: str) -> int:
    async def go() -> int:
        engine = make_engine(url)
        try:
            return await count(engine, f"SELECT count(*) FROM {table}")  # noqa: S608
        finally:
            await engine.dispose()

    return asyncio.run(go())


def all_rows(url: str) -> tuple[int, ...]:
    return tuple(rows(url, t) for t in ("meetings", "rooms", "participants", "events"))


def created(client: TestClient, headers: dict[str, str], **extra: object) -> str:
    response = client.post("/v1/meetings", json=body(**extra), headers=headers)
    assert response.status_code == 201, response.text
    meeting_id: str = response.json()["id"]
    return meeting_id


def at_store(url: str, consumer: str, params: MeetingParams) -> UUID:
    """A meeting written past the API -- a term the API would refuse."""

    async def go() -> UUID:
        engine = make_engine(url)
        try:
            meeting, _ = await create_meeting(engine, consumer, params)
            return meeting.id
        finally:
            await engine.dispose()

    return asyncio.run(go())


# -- the key ----------------------------------------------------------------


@pytest.mark.parametrize(
    "header",
    [None, "Basic abc", "Bearer", "Bearer   ", "bearerx abc", "Bearer unknown-key"],
)
def test_no_key_or_an_unknown_one_is_401_with_nothing_else(
    client: TestClient, migrated_db: str, header: str | None
) -> None:
    headers = {} if header is None else {"Authorization": header}
    before = all_rows(migrated_db)
    for method, path in [
        ("POST", "/v1/meetings"),
        ("GET", f"/v1/meetings/{uuid4()}"),
        ("PATCH", f"/v1/meetings/{uuid4()}"),
        ("POST", f"/v1/meetings/{uuid4()}/close"),
    ]:
        response = client.request(method, path, json=body(), headers=headers)
        assert response.status_code == 401
        assert response.json() == {"error": {"code": "unauthorized"}}
        assert response.headers["WWW-Authenticate"] == "Bearer"
    assert all_rows(migrated_db) == before


@pytest.mark.parametrize("scheme", ["Basic", "Token", "Bearerx", ""])
def test_a_real_key_under_another_scheme_is_401(
    client: TestClient, keys: Keys, scheme: str
) -> None:
    response = client.post(
        "/v1/meetings",
        json=body(),
        headers={"Authorization": f"{scheme} {keys.alpha}".strip()},
    )
    assert response.status_code == 401
    assert response.json() == {"error": {"code": "unauthorized"}}


def test_the_current_and_the_next_key_are_one_consumer(
    client: TestClient, keys: Keys
) -> None:
    meeting_id = created(client, bearer(keys.alpha))
    read = client.get(f"/v1/meetings/{meeting_id}", headers=bearer(keys.alpha_next))
    assert read.status_code == 200
    assert read.json()["id"] == meeting_id


def test_the_scheme_is_read_in_any_case(client: TestClient, keys: Keys) -> None:
    response = client.post(
        "/v1/meetings", json=body(), headers={"Authorization": f"bEaReR {keys.alpha}"}
    )
    assert response.status_code == 201


def test_a_bad_key_comes_before_a_bad_body(client: TestClient) -> None:
    """``401`` first, whatever the body: a parsed body out of form, and a body
    the framework cannot parse at all (its check runs before any dependency)."""
    bad = {"Authorization": "Bearer nobody"}
    for response in (
        client.post("/v1/meetings", json={"surplus": 1}, headers=bad),
        client.post(
            "/v1/meetings",
            content=b"{",
            headers={**bad, "content-type": "application/json"},
        ),
        client.patch(f"/v1/meetings/{uuid4()}", content=b"[", headers=bad),
    ):
        assert response.status_code == 401
        assert response.json() == {"error": {"code": "unauthorized"}}


def test_no_key_reaches_the_log(
    client: TestClient, keys: Keys, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        meeting_id = created(client, bearer(keys.alpha))
        client.get(f"/v1/meetings/{meeting_id}", headers=bearer(keys.alpha_next))
        client.get(f"/v1/meetings/{uuid4()}", headers=bearer(keys.beta))
        client.post("/v1/meetings", json={}, headers=bearer(keys.alpha))
    assert caplog.records
    logged = "\n".join(r.getMessage() + repr(r.__dict__) for r in caplog.records)
    for key in (keys.alpha, keys.alpha_next, keys.beta):
        assert key not in logged


# -- create -----------------------------------------------------------------


def test_create_gives_201_and_the_meeting(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    sent = body(
        wait_for_host=False,
        host_entry_from=later(days=1),
        participant_entry_from=later(days=1, minutes=10),
        creation_key="k-1",
    )
    response = client.post("/v1/meetings", json=sent, headers=alpha)
    assert response.status_code == 201
    meeting = response.json()
    assert set(meeting) == FIELDS
    for name in ("closes_at", "host_entry_from", "participant_entry_from"):
        assert meeting[name] == sent[name]
    assert meeting["max_participants"] == 3
    assert meeting["wait_for_host"] is False
    assert (meeting["closed_at"], meeting["closed_by"]) == (None, None)
    assert meeting["created_at"].endswith("Z")
    assert UUID(meeting["main_room_id"])
    assert (rows(migrated_db, "meetings"), rows(migrated_db, "rooms")) == (1, 1)


def test_create_with_the_required_fields_only_takes_the_defaults(
    client: TestClient, alpha: dict[str, str]
) -> None:
    response = client.post("/v1/meetings", json=body(), headers=alpha)
    assert response.status_code == 201
    meeting = response.json()
    assert meeting["wait_for_host"] is True
    assert meeting["host_entry_from"] is None
    assert meeting["participant_entry_from"] is None


def test_a_time_with_an_offset_is_the_same_moment_in_z(
    client: TestClient, alpha: dict[str, str]
) -> None:
    moment = datetime.now(UTC).replace(microsecond=0) + timedelta(days=3)
    shifted = (moment + timedelta(hours=3)).strftime("%Y-%m-%dT%H:%M:%S+03:00")
    fraction = (moment + timedelta(microseconds=5)).isoformat()
    for sent, expected in ((shifted, instant(moment)), (fraction, None)):
        response = client.post(
            "/v1/meetings",
            json={"closes_at": sent, "max_participants": 1},
            headers=alpha,
        )
        assert response.status_code == 201
        given = response.json()["closes_at"]
        if expected is not None:
            assert given == expected
        else:
            assert given.endswith(".000005Z")
    assert instant(moment).endswith("Z")


def test_a_repeated_creation_key_gives_200_and_the_same_meeting(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    sent = body(creation_key="k-1")
    first = client.post("/v1/meetings", json=sent, headers=alpha)
    again = client.post("/v1/meetings", json=sent, headers=alpha)
    assert (first.status_code, again.status_code) == (201, 200)
    assert again.json() == first.json()
    assert (rows(migrated_db, "meetings"), rows(migrated_db, "rooms")) == (1, 1)


def test_a_creation_key_with_other_parameters_is_409_and_no_write(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    client.post("/v1/meetings", json=body(creation_key="k-1"), headers=alpha)
    before = all_rows(migrated_db)
    response = client.post(
        "/v1/meetings", json=body(creation_key="k-1", max_participants=9), headers=alpha
    )
    assert response.status_code == 409
    assert response.json() == {"error": {"code": "creation_key_reused"}}
    assert all_rows(migrated_db) == before


def test_isolation_a_creation_key_is_each_consumers_own(
    client: TestClient, alpha: dict[str, str], beta: dict[str, str]
) -> None:
    sent = body(creation_key="k-1")
    mine = client.post("/v1/meetings", json=sent, headers=alpha)
    theirs = client.post("/v1/meetings", json=sent, headers=beta)
    assert (mine.status_code, theirs.status_code) == (201, 201)
    assert mine.json()["id"] != theirs.json()["id"]


DROP = object()  # the field is not sent

INVALID_CREATE: list[tuple[dict[str, object] | None, str]] = [
    (None, "closes_at"),
    ({"closes_at": DROP}, "closes_at"),
    ({"max_participants": DROP}, "max_participants"),
    ({"closes_at": "+2d"}, "closes_at"),
    ({"closes_at": "2030-01-01T10:00:00"}, "closes_at"),
    ({"closes_at": 1900000000}, "closes_at"),
    ({"closes_at": None}, "closes_at"),
    ({"closes_at": "2000-01-01T10:00:00Z"}, "closes_at"),
    ({"max_participants": None}, "max_participants"),
    ({"max_participants": 0}, "max_participants"),
    ({"max_participants": -1}, "max_participants"),
    ({"max_participants": "5"}, "max_participants"),
    ({"max_participants": 5.0}, "max_participants"),
    ({"max_participants": True}, "max_participants"),
    ({"max_participants": 2_147_483_648}, "max_participants"),
    ({"wait_for_host": 1}, "wait_for_host"),
    ({"wait_for_host": "true"}, "wait_for_host"),
    ({"wait_for_host": None}, "wait_for_host"),
    ({"host_entry_from": "2030-01-01T10:00:00"}, "host_entry_from"),
    ({"participant_entry_from": 0}, "participant_entry_from"),
    ({"creation_key": ""}, "creation_key"),
    ({"creation_key": "k" * 129}, "creation_key"),
    ({"creation_key": 7}, "creation_key"),
    ({"surplus": 1}, "surplus"),
    ({"closed_at": None}, "closed_at"),
]


@pytest.mark.parametrize(("change", "field"), INVALID_CREATE)
def test_a_body_out_of_form_is_422_with_its_field_and_no_write(
    client: TestClient,
    alpha: dict[str, str],
    migrated_db: str,
    change: dict[str, object] | None,
    field: str,
) -> None:
    """``None`` -- an empty object; ``DROP`` -- the field is not sent."""
    sent: dict[str, object] = {}
    if change is not None:
        merged = {**body(), **change}
        sent = {name: value for name, value in merged.items() if value is not DROP}
    before = all_rows(migrated_db)
    response = client.post("/v1/meetings", json=sent, headers=alpha)
    assert response.status_code == 422, response.text
    assert response.json() == {"error": {"code": "invalid", "field": field}}
    assert all_rows(migrated_db) == before


@pytest.mark.parametrize(
    "raw",
    [b"{", b"[]", b'"text"', b"12"],
)
def test_a_body_that_is_not_an_object_is_422_body(
    client: TestClient, alpha: dict[str, str], raw: bytes
) -> None:
    response = client.post(
        "/v1/meetings",
        content=raw,
        headers={**alpha, "content-type": "application/json"},
    )
    assert response.status_code == 422
    assert response.json() == {"error": {"code": "invalid", "field": "body"}}


def test_two_creations_at_once_with_one_key_are_201_and_200(
    app: ASGIApp, alpha: dict[str, str], migrated_db: str
) -> None:
    """Over HTTP, both at once: one makes the meeting, the other finds it."""

    async def go() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://m") as c:
            return list(
                await asyncio.gather(
                    *(
                        c.post("/v1/meetings", json=sent, headers=alpha)
                        for _ in range(6)
                    )
                )
            )

    sent = body(creation_key="k-1")
    responses = asyncio.run(go())
    codes = sorted(r.status_code for r in responses)
    assert codes == [200, 200, 200, 200, 200, 201]
    assert len({r.json()["id"] for r in responses}) == 1
    assert rows(migrated_db, "meetings") == 1


# -- read -------------------------------------------------------------------


def test_read_gives_the_meeting(client: TestClient, alpha: dict[str, str]) -> None:
    sent = client.post("/v1/meetings", json=body(), headers=alpha).json()
    read = client.get(f"/v1/meetings/{sent['id']}", headers=alpha)
    assert read.status_code == 200
    assert read.json() == sent


def test_isolation_a_meeting_of_another_is_404_as_one_that_is_not(
    client: TestClient, alpha: dict[str, str], beta: dict[str, str]
) -> None:
    meeting_id = created(client, alpha)
    theirs = client.get(f"/v1/meetings/{meeting_id}", headers=beta)
    missing = client.get(f"/v1/meetings/{uuid4()}", headers=beta)
    assert (theirs.status_code, missing.status_code) == (404, 404)
    assert theirs.content == missing.content == b'{"error":{"code":"not_found"}}'
    assert client.get(f"/v1/meetings/{meeting_id}", headers=alpha).status_code == 200


@pytest.mark.parametrize("path", ["not-a-uuid", "1", "00000000-0000-0000-0000"])
def test_a_path_that_names_no_meeting_is_404(
    client: TestClient, alpha: dict[str, str], path: str
) -> None:
    for response in (
        client.get(f"/v1/meetings/{path}", headers=alpha),
        client.patch(f"/v1/meetings/{path}", json={}, headers=alpha),
        client.post(f"/v1/meetings/{path}/close", headers=alpha),
    ):
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "not_found"}}


def test_a_path_or_method_meet_has_not_is_404_not_found(
    client: TestClient, alpha: dict[str, str]
) -> None:
    meeting_id = created(client, alpha)
    for response in (
        client.get("/v1/nothing", headers=alpha),
        client.delete(f"/v1/meetings/{meeting_id}", headers=alpha),
        client.put(f"/v1/meetings/{meeting_id}", json=body(), headers=alpha),
        client.post("/health"),
    ):
        assert response.status_code == 404
        assert response.json() == {"error": {"code": "not_found"}}
    assert client.get("/health").json()["service"] == "meet"


# -- change -----------------------------------------------------------------


def test_an_empty_change_changes_nothing(
    client: TestClient, alpha: dict[str, str]
) -> None:
    before = client.post("/v1/meetings", json=body(), headers=alpha).json()
    response = client.patch(f"/v1/meetings/{before['id']}", json={}, headers=alpha)
    assert response.status_code == 200
    assert response.json() == before


def test_a_change_of_one_and_of_several_parameters(
    client: TestClient, alpha: dict[str, str]
) -> None:
    meeting = client.post(
        "/v1/meetings", json=body(host_entry_from=later(days=1)), headers=alpha
    ).json()
    path = f"/v1/meetings/{meeting['id']}"
    moved = later(days=9)
    one = client.patch(path, json={"closes_at": moved}, headers=alpha)
    assert one.status_code == 200
    assert one.json() == {**meeting, "closes_at": moved}
    several = client.patch(
        path,
        json={"max_participants": 7, "wait_for_host": False, "host_entry_from": None},
        headers=alpha,
    )
    assert several.status_code == 200
    assert several.json() == {
        **meeting,
        "closes_at": moved,
        "max_participants": 7,
        "wait_for_host": False,
        "host_entry_from": None,
    }
    assert client.get(path, headers=alpha).json() == several.json()


INVALID_CHANGE = [
    ({"closes_at": None}, "closes_at"),
    ({"closes_at": "2000-01-01T10:00:00Z"}, "closes_at"),
    ({"closes_at": "2030-01-01T10:00:00"}, "closes_at"),
    ({"max_participants": None}, "max_participants"),
    ({"max_participants": 0}, "max_participants"),
    ({"wait_for_host": None}, "wait_for_host"),
    ({"host_entry_from": 5}, "host_entry_from"),
    ({"creation_key": "k"}, "creation_key"),
    ({"closed_at": None}, "closed_at"),
    ({"id": str(uuid4())}, "id"),
]


@pytest.mark.parametrize(("change", "field"), INVALID_CHANGE)
def test_a_change_out_of_form_is_422_and_changes_nothing(
    client: TestClient,
    alpha: dict[str, str],
    change: dict[str, object],
    field: str,
) -> None:
    before = client.post("/v1/meetings", json=body(), headers=alpha).json()
    path = f"/v1/meetings/{before['id']}"
    response = client.patch(path, json=change, headers=alpha)
    assert response.status_code == 422
    assert response.json() == {"error": {"code": "invalid", "field": field}}
    assert client.get(path, headers=alpha).json() == before


def test_a_closed_meeting_is_not_changed_409_with_its_facts(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    meeting_id = created(client, alpha)
    closed = client.post(f"/v1/meetings/{meeting_id}/close", headers=alpha).json()
    before = all_rows(migrated_db)
    response = client.patch(
        f"/v1/meetings/{meeting_id}", json={"max_participants": 9}, headers=alpha
    )
    assert response.status_code == 409
    assert response.json() == {
        "error": {
            "code": "closed",
            "closed_at": closed["closed_at"],
            "closed_by": "consumer",
        }
    }
    assert client.get(f"/v1/meetings/{meeting_id}", headers=alpha).json() == closed
    assert all_rows(migrated_db) == before


def test_isolation_a_meeting_of_another_is_not_changed(
    client: TestClient, alpha: dict[str, str], beta: dict[str, str]
) -> None:
    before = client.post("/v1/meetings", json=body(), headers=alpha).json()
    path = f"/v1/meetings/{before['id']}"
    theirs = client.patch(path, json={"max_participants": 9}, headers=beta)
    missing = client.patch(
        f"/v1/meetings/{uuid4()}", json={"max_participants": 9}, headers=beta
    )
    assert (theirs.status_code, missing.status_code) == (404, 404)
    assert theirs.content == missing.content
    assert client.get(path, headers=alpha).json() == before


# -- close ------------------------------------------------------------------


def _events(url: str, meeting_id: str) -> list[str]:
    async def go() -> list[str]:
        engine = make_engine(url)
        try:
            async with engine.connect() as conn:
                found = await conn.execute(
                    text(
                        "SELECT kind || ':' || coalesce(closed_by, '-') FROM events"
                        " WHERE meeting_id = :m ORDER BY id"
                    ),
                    {"m": meeting_id},
                )
                return [str(row[0]) for row in found]
        finally:
            await engine.dispose()

    return asyncio.run(go())


def test_close_closes_once(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    meeting = client.post("/v1/meetings", json=body(), headers=alpha).json()
    path = f"/v1/meetings/{meeting['id']}/close"
    first = client.post(path, headers=alpha)
    again = client.post(path, headers=alpha)
    assert (first.status_code, again.status_code) == (200, 200)
    closed = first.json()
    assert closed["closed_by"] == "consumer"
    assert closed["closed_at"].endswith("Z")
    assert closed == {
        **meeting,
        "closed_at": closed["closed_at"],
        "closed_by": "consumer",
    }
    assert again.json() == closed
    assert _events(migrated_db, meeting["id"]) == ["closed:consumer"]


@pytest.mark.parametrize("by", ["host", "term"])
def test_close_of_a_meeting_closed_another_way_keeps_its_facts(
    client: TestClient, alpha: dict[str, str], migrated_db: str, by: str
) -> None:
    meeting_id = created(client, alpha)
    when = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)

    async def go() -> None:
        engine = make_engine(migrated_db)
        try:
            await close_meeting(engine, ALPHA, UUID(meeting_id), by, when)  # type: ignore[arg-type]
        finally:
            await engine.dispose()

    asyncio.run(go())
    response = client.post(f"/v1/meetings/{meeting_id}/close", headers=alpha)
    assert response.status_code == 200
    assert (response.json()["closed_at"], response.json()["closed_by"]) == (
        instant(when),
        by,
    )
    assert _events(migrated_db, meeting_id) == [f"closed:{by}"]


def test_isolation_a_meeting_of_another_is_not_closed(
    client: TestClient, alpha: dict[str, str], beta: dict[str, str], migrated_db: str
) -> None:
    meeting_id = created(client, alpha)
    theirs = client.post(f"/v1/meetings/{meeting_id}/close", headers=beta)
    missing = client.post(f"/v1/meetings/{uuid4()}/close", headers=beta)
    assert (theirs.status_code, missing.status_code) == (404, 404)
    assert theirs.content == missing.content
    assert (
        client.get(f"/v1/meetings/{meeting_id}", headers=alpha).json()["closed_at"]
        is None
    )
    assert _events(migrated_db, meeting_id) == []


def test_closes_at_once_give_one_closing(
    app: ASGIApp, alpha: dict[str, str], migrated_db: str
) -> None:
    async def go(meeting_id: str) -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://m") as c:
            return list(
                await asyncio.gather(
                    *(
                        c.post(f"/v1/meetings/{meeting_id}/close", headers=alpha)
                        for _ in range(6)
                    )
                )
            )

    with TestClient(app) as client:
        meeting_id = created(client, alpha)
    responses = asyncio.run(go(meeting_id))
    assert {r.status_code for r in responses} == {200}
    assert len({(r.json()["closed_at"], r.json()["closed_by"]) for r in responses}) == 1
    assert _events(migrated_db, meeting_id) == ["closed:consumer"]


# -- a term that has come (the gate's answer, item 12) -----------------------


@pytest.fixture
def expired(migrated_db: str) -> tuple[str, datetime]:
    """An open meeting of alpha whose term came an hour ago."""
    term = datetime.now(UTC).replace(microsecond=0) - timedelta(hours=1)
    meeting_id = at_store(
        migrated_db, ALPHA, MeetingParams(max_participants=2, closes_at=term)
    )
    return str(meeting_id), term


def test_reading_a_meeting_whose_term_has_come_closes_it_by_term(
    client: TestClient,
    alpha: dict[str, str],
    migrated_db: str,
    expired: tuple[str, datetime],
) -> None:
    meeting_id, term = expired
    response = client.get(f"/v1/meetings/{meeting_id}", headers=alpha)
    assert response.status_code == 200
    assert (response.json()["closed_at"], response.json()["closed_by"]) == (
        instant(term),
        "term",
    )
    assert client.get(f"/v1/meetings/{meeting_id}", headers=alpha).json() == (
        response.json()
    )
    assert _events(migrated_db, meeting_id) == ["closed:term"]


def test_changing_a_meeting_whose_term_has_come_is_409_closed_by_term(
    client: TestClient,
    alpha: dict[str, str],
    migrated_db: str,
    expired: tuple[str, datetime],
) -> None:
    meeting_id, term = expired
    response = client.patch(
        f"/v1/meetings/{meeting_id}",
        json={"closes_at": later(days=3)},
        headers=alpha,
    )
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "closed", "closed_at": instant(term), "closed_by": "term"}
    }
    read = client.get(f"/v1/meetings/{meeting_id}", headers=alpha).json()
    assert read["closes_at"] == instant(term)
    assert _events(migrated_db, meeting_id) == ["closed:term"]


def test_closing_a_meeting_whose_term_has_come_is_closed_by_term(
    client: TestClient,
    alpha: dict[str, str],
    migrated_db: str,
    expired: tuple[str, datetime],
) -> None:
    meeting_id, term = expired
    response = client.post(f"/v1/meetings/{meeting_id}/close", headers=alpha)
    assert response.status_code == 200
    assert (response.json()["closed_at"], response.json()["closed_by"]) == (
        instant(term),
        "term",
    )
    assert _events(migrated_db, meeting_id) == ["closed:term"]


def test_isolation_a_term_is_not_settled_by_another(
    client: TestClient,
    beta: dict[str, str],
    alpha: dict[str, str],
    migrated_db: str,
    expired: tuple[str, datetime],
) -> None:
    """beta touching alpha's meeting writes nothing: still open, no event."""
    meeting_id, _ = expired
    for response in (
        client.get(f"/v1/meetings/{meeting_id}", headers=beta),
        client.patch(f"/v1/meetings/{meeting_id}", json={}, headers=beta),
        client.post(f"/v1/meetings/{meeting_id}/close", headers=beta),
    ):
        assert response.status_code == 404
    assert _events(migrated_db, meeting_id) == []


# -- races (par0 8) -----------------------------------------------------------


async def wait_for_waiting(engine: AsyncEngine, holder_pid: int, n: int) -> None:
    """Until ``n`` backends of this database wait on a lock, the holder's or
    one queued behind it: a second waiter on a row is blocked by the first
    waiter, not by the holder, so ``pg_blocking_pids`` of the holder alone
    would count one."""
    deadline = asyncio.get_running_loop().time() + LOCK_WAIT_S
    while asyncio.get_running_loop().time() < deadline:
        async with engine.connect() as watcher:
            waiting = await watcher.scalar(
                text(
                    "SELECT count(*) FROM pg_stat_activity"
                    " WHERE datname = current_database() AND pid <> :holder"
                    " AND wait_event_type = 'Lock'"
                ),
                {"holder": holder_pid},
            )
        if waiting is not None and int(waiting) >= n:
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"fewer than {n} transactions waited on the lock")


def test_a_change_waits_for_a_close_in_progress_and_is_409(
    app: ASGIApp, alpha: dict[str, str], migrated_db: str
) -> None:
    """The change takes the meeting's row first: a close in progress holds
    it, the change waits, then sees the meeting closed and changes nothing."""
    with TestClient(app) as client:
        meeting_id = created(client, alpha)
    when = datetime.now(UTC).replace(microsecond=0)

    async def go() -> httpx.Response:
        engine = make_engine(migrated_db)
        transport = httpx.ASGITransport(app=app)
        try:
            async with (
                engine.connect() as closer,
                httpx.AsyncClient(transport=transport, base_url="http://m") as c,
            ):
                await closer.begin()
                await lock_meeting(closer, UUID(meeting_id))
                await closer.execute(
                    text(
                        "UPDATE meetings SET closed_at = :t, closed_by = 'host'"
                        " WHERE id = :m"
                    ),
                    {"t": when, "m": meeting_id},
                )
                raw = await closer.get_raw_connection()
                pid = raw.driver_connection.get_server_pid()  # type: ignore[union-attr]
                racing = asyncio.create_task(
                    c.patch(
                        f"/v1/meetings/{meeting_id}",
                        json={"max_participants": 9},
                        headers=alpha,
                    )
                )
                await wait_for_waiting(engine, pid, 1)
                await closer.commit()
                return await racing
        finally:
            await engine.dispose()

    response = asyncio.run(go())
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "closed", "closed_at": instant(when), "closed_by": "host"}
    }
    with TestClient(app) as client:
        read = client.get(f"/v1/meetings/{meeting_id}", headers=alpha).json()
    assert read["max_participants"] == 3


def test_a_touch_and_a_close_of_a_meeting_whose_term_has_come_close_it_once(
    app: ASGIApp,
    alpha: dict[str, str],
    migrated_db: str,
    expired: tuple[str, datetime],
) -> None:
    """A read and a close of the host, both waiting on the meeting's row,
    then both running: one closing by term at the term, one event."""
    meeting_id, term = expired

    async def go() -> tuple[httpx.Response, object]:
        engine = make_engine(migrated_db)
        transport = httpx.ASGITransport(app=app)
        try:
            async with (
                engine.connect() as keeper,
                httpx.AsyncClient(transport=transport, base_url="http://m") as c,
            ):
                await keeper.begin()
                await lock_meeting(keeper, UUID(meeting_id))
                raw = await keeper.get_raw_connection()
                pid = raw.driver_connection.get_server_pid()  # type: ignore[union-attr]
                reading = asyncio.create_task(
                    c.get(f"/v1/meetings/{meeting_id}", headers=alpha)
                )
                closing = asyncio.create_task(
                    close_meeting(
                        engine, ALPHA, UUID(meeting_id), "host", datetime.now(UTC)
                    )
                )
                await wait_for_waiting(engine, pid, 2)
                await keeper.commit()
                return await reading, await closing
        finally:
            await engine.dispose()

    read, closed = asyncio.run(go())
    assert read.status_code == 200
    assert (read.json()["closed_at"], read.json()["closed_by"]) == (
        instant(term),
        "term",
    )
    assert closed is not None
    assert (closed.closed_at, closed.closed_by) == (term, "term")  # type: ignore[attr-defined]
    assert _events(migrated_db, meeting_id) == ["closed:term"]


# -- the database out of reach ------------------------------------------------


def test_a_database_out_of_reach_is_503_unavailable(
    unreachable_url: str, settings: Settings, keys: Keys
) -> None:
    app = create_app(settings, unreachable_url, keys.file)
    with TestClient(app) as client:
        headers = bearer(keys.alpha)
        meeting = f"/v1/meetings/{uuid4()}"
        for response in (
            client.post("/v1/meetings", json=body(), headers=headers),
            client.get(meeting, headers=headers),
            client.patch(meeting, json={}, headers=headers),
            client.post(f"{meeting}/close", headers=headers),
        ):
            assert response.status_code == 503
            assert response.json() == {"error": {"code": "unavailable"}}
        assert client.get("/health").json()["checks"]["db"] == "error"
