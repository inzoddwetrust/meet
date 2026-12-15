"""Entries (DM-176): ``POST /v1/meetings/{id}/entries`` -- the token in the
form prosody takes, every refusal in the order of API v1 4 with its facts and
no write beside it, the limit counted on the people inside, the display name
nowhere but in the token, the races with closing.

These tests prove the token is built right: signed HS256 with the shared
secret, with the claims ``mod_auth_token`` and ``mod_token_affiliation``
read. That prosody takes it is proved on the live stack (DM-178, DM-179).
"""

import asyncio
import base64
import hashlib
import hmac
import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from starlette.types import ASGIApp

from app.api import instant
from app.config import Settings
from app.database import make_engine
from app.entry_token import ENTRY_TOKEN_TTL_S
from app.main import create_app
from app.store import MeetingParams, create_meeting, record_event
from tests.conftest import PUBLIC_HOST, client_for, new_key, settings_env
from tests.test_store import count, lock_meeting

ALPHA, BETA = "alpha", "beta"
NAME = 'Zq "Marker" <Name> Ü'
LOCK_WAIT_S = 10.0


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


def later(**delta: float) -> str:
    return instant(datetime.now(UTC) + timedelta(**delta))


def meeting(
    client: TestClient, headers: dict[str, str], **extra: object
) -> dict[str, str]:
    sent = {"closes_at": later(days=2), "max_participants": 2, **extra}
    response = client.post("/v1/meetings", json=sent, headers=headers)
    assert response.status_code == 201, response.text
    made: dict[str, str] = response.json()
    return made


def entry(
    client: TestClient,
    headers: dict[str, str],
    meeting_id: str,
    participant_id: str = "p-1",
    role: str = "participant",
    display_name: str = NAME,
) -> httpx.Response:
    response: httpx.Response = client.post(
        f"/v1/meetings/{meeting_id}/entries",
        json={
            "participant_id": participant_id,
            "role": role,
            "display_name": display_name,
        },
        headers=headers,
    )
    return response


def _unpad(segment: str) -> bytes:
    return base64.urlsafe_b64decode(segment + "=" * (-len(segment) % 4))


def decoded(token: str, secret: str) -> tuple[dict[str, object], dict[str, object]]:
    """Header and claims of an HS256 JWT whose signature ``secret`` makes --
    checked here by RFC 7515 itself, not by the code that signs."""
    head, body, signature = token.split(".")
    expected = hmac.new(
        secret.encode(), f"{head}.{body}".encode(), hashlib.sha256
    ).digest()
    if not hmac.compare_digest(_unpad(signature), expected):
        raise ValueError("signature")
    header: dict[str, object] = json.loads(_unpad(head))
    claims: dict[str, object] = json.loads(_unpad(body))
    return header, claims


def rows(url: str, statement: str) -> int:
    async def go() -> int:
        engine = make_engine(url)
        try:
            return await count(engine, statement)
        finally:
            await engine.dispose()

    return asyncio.run(go())


def participants(url: str) -> int:
    return rows(url, "SELECT count(*) FROM participants")


def moved(
    url: str,
    meeting_id: str,
    room_id: str,
    participant_id: str,
    kind: str,
    at: datetime,
) -> None:
    """An event of movement, as prosody will write it (DM-179)."""

    async def go() -> None:
        engine = make_engine(url)
        try:
            written = await record_event(
                engine,
                ALPHA,
                UUID(meeting_id),
                kind,  # type: ignore[arg-type]
                UUID(room_id),
                participant_id,
                at,
                f"{participant_id}-{kind}-{at.timestamp()}",
            )
            assert written is not None
        finally:
            await engine.dispose()

    asyncio.run(go())


# -- the token and the answer -----------------------------------------------------


@pytest.mark.parametrize("role", ["host", "participant"])
def test_an_entry_is_201_with_what_a_client_connects_by(
    client: TestClient,
    alpha: dict[str, str],
    settings: Settings,
    migrated_db: str,
    role: str,
) -> None:
    """The token, and everything a client library connects to the stack by
    from another page (DM-297): the address of the signalling already with
    its room, the XMPP domain, the domain of the rooms, the stack's STUN.

    Replaces ``test_an_entry_is_201_with_four_fields_and_a_token_prosody_
    reads`` (DM-176), made false by DM-297: the answer has seven fields, and
    ``service_url`` carries ``?room=`` -- without it prosody drops "end for
    everyone" and the commands of breakout rooms, and the library does not
    add it. The values are written out, not read from the constants: a
    constant changed alone must turn this red."""
    made = meeting(client, alpha)
    before = datetime.now(UTC).replace(microsecond=0)
    response = entry(client, alpha, made["id"], role=role)
    assert response.status_code == 201
    answer = response.json()
    room = made["main_room_id"]
    assert {k: v for k, v in answer.items() if k not in ("token", "expires_at")} == {
        "room": room,
        "service_url": f"https://{PUBLIC_HOST}/http-bind?room={room}",
        "xmpp_domain": "meet.jitsi",
        "muc_domain": "muc.meet.jitsi",
        "stun_urls": [f"stun:{PUBLIC_HOST}:3478"],
    }
    assert set(answer) == {
        "token",
        "expires_at",
        "room",
        "service_url",
        "xmpp_domain",
        "muc_domain",
        "stun_urls",
    }
    header, claims = decoded(answer["token"], settings.jwt_secret.get_secret_value())
    assert header == {"alg": "HS256", "typ": "JWT"}
    user: dict[str, object] = {"id": "p-1", "name": NAME}
    if role == "host":
        user["moderator"] = True
    assert {k: v for k, v in claims.items() if k not in ("iat", "exp")} == {
        "iss": "meet",
        "aud": "meet",
        "sub": "meet.jitsi",
        "room": made["main_room_id"],
        "context": {"user": user},
    }
    assert isinstance(claims["iat"], int) and isinstance(claims["exp"], int)
    assert claims["exp"] - claims["iat"] == ENTRY_TOKEN_TTL_S
    assert before.timestamp() <= claims["iat"] <= before.timestamp() + 5
    assert answer["expires_at"] == instant(datetime.fromtimestamp(claims["exp"], UTC))
    assert answer["expires_at"].endswith("Z")
    assert participants(migrated_db) == 1


@pytest.mark.parametrize("given", ["meet.test", "MEET.TEST", "Meet.Test"])
def test_the_host_in_the_addresses_is_lower_case(
    migrated_db: str, keys: Keys, given: str
) -> None:
    """DM-297: the host of meet's domain as the passport gives it, in any
    case, comes in the address of the signalling and of STUN in lower case
    -- DNS does not tell case apart, a client comparing strings does."""
    settings = Settings.model_validate({**settings_env(), "MEET_PUBLIC_HOST": given})
    headers = {"Authorization": f"Bearer {keys.alpha}"}
    for client in client_for(create_app(settings, migrated_db, keys.file)):
        made = meeting(client, headers)
        answer = entry(client, headers, made["id"]).json()
        room = made["main_room_id"]
        assert answer["service_url"] == f"https://meet.test/http-bind?room={room}"
        assert answer["stun_urls"] == ["stun:meet.test:3478"]


def test_the_room_is_lower_case_in_the_answer_and_its_address(
    client: TestClient, alpha: dict[str, str]
) -> None:
    """DM-297: lib-jitsi-meet refuses a conference whose name is not in lower
    case (``JitsiConference.ts:423``); the room of an entry and its
    ``?room=`` are the main room's id as a UUID writes it, in lower case."""
    made = meeting(client, alpha)
    answer = entry(client, alpha, made["id"], role="host").json()
    room = answer["room"]
    assert room == str(UUID(made["main_room_id"])) == room.lower()
    assert answer["service_url"].endswith(f"?room={room}")


def test_a_token_does_not_verify_under_another_key(
    client: TestClient, alpha: dict[str, str], settings: Settings
) -> None:
    token = entry(client, alpha, meeting(client, alpha)["id"]).json()["token"]
    decoded(token, settings.jwt_secret.get_secret_value())
    with pytest.raises(ValueError, match="signature"):
        decoded(token, new_key())
    head, body, signature = token.split(".")
    forged = base64.urlsafe_b64encode(
        json.dumps({**json.loads(_unpad(body)), "room": "other"}).encode()
    ).rstrip(b"=")
    with pytest.raises(ValueError, match="signature"):
        decoded(
            f"{head}.{forged.decode()}.{signature}",
            settings.jwt_secret.get_secret_value(),
        )


def test_a_name_with_quotes_and_angle_brackets_goes_as_it_is(
    client: TestClient, alpha: dict[str, str], settings: Settings
) -> None:
    name = "a\"b'c<d>e&f\\g"
    response = entry(client, alpha, meeting(client, alpha)["id"], display_name=name)
    assert response.status_code == 201
    _, claims = decoded(
        response.json()["token"], settings.jwt_secret.get_secret_value()
    )
    assert claims["context"] == {"user": {"id": "p-1", "name": name}}


# -- form and key ------------------------------------------------------------------


INVALID = [
    ({"participant_id": None}, "participant_id"),
    ({"role": None}, "role"),
    ({"display_name": None}, "display_name"),
    ({"participant_id": ""}, "participant_id"),
    ({"participant_id": "p" * 129}, "participant_id"),
    ({"participant_id": 5}, "participant_id"),
    ({"role": "guest"}, "role"),
    ({"role": "HOST"}, "role"),
    ({"display_name": ""}, "display_name"),
    ({"display_name": "n" * 101}, "display_name"),
    ({"display_name": "line\nbreak"}, "display_name"),
    ({"display_name": "tab\there"}, "display_name"),
    ({"display_name": "nul\x00"}, "display_name"),
    ({"display_name": "del\x7f"}, "display_name"),
    ({"display_name": 7}, "display_name"),
    ({"surplus": 1}, "surplus"),
]


@pytest.mark.parametrize(("change", "field"), INVALID)
def test_a_body_out_of_form_is_422_with_its_field_and_no_write(
    client: TestClient,
    alpha: dict[str, str],
    migrated_db: str,
    change: dict[str, object],
    field: str,
) -> None:
    made = meeting(client, alpha)
    sent: dict[str, object] = {
        "participant_id": "p-1",
        "role": "participant",
        "display_name": NAME,
    }
    sent.update(change)
    sent = {k: v for k, v in sent.items() if v is not None}
    response = client.post(
        f"/v1/meetings/{made['id']}/entries", json=sent, headers=alpha
    )
    assert response.status_code == 422
    assert response.json() == {"error": {"code": "invalid", "field": field}}
    assert participants(migrated_db) == 0


@pytest.mark.parametrize("raw", [b"{", b"[]", b'"x"'])
def test_a_body_that_is_not_an_object_is_422_body(
    client: TestClient, alpha: dict[str, str], raw: bytes
) -> None:
    made = meeting(client, alpha)
    response = client.post(
        f"/v1/meetings/{made['id']}/entries",
        content=raw,
        headers={**alpha, "content-type": "application/json"},
    )
    assert response.json() == {"error": {"code": "invalid", "field": "body"}}


@pytest.mark.parametrize("header", [None, "Basic x", "Bearer unknown"])
def test_no_key_is_401(
    client: TestClient, alpha: dict[str, str], migrated_db: str, header: str | None
) -> None:
    made = meeting(client, alpha)
    headers = {} if header is None else {"Authorization": header}
    response = entry(client, headers, made["id"])
    assert response.status_code == 401
    assert response.json() == {"error": {"code": "unauthorized"}}
    assert participants(migrated_db) == 0


# -- the meeting --------------------------------------------------------------------


def test_isolation_a_meeting_of_another_is_404_as_one_that_is_not(
    client: TestClient, alpha: dict[str, str], beta: dict[str, str], migrated_db: str
) -> None:
    made = meeting(client, alpha)
    theirs = entry(client, beta, made["id"])
    missing = entry(client, beta, str(uuid4()))
    assert (theirs.status_code, missing.status_code) == (404, 404)
    assert theirs.content == missing.content == b'{"error":{"code":"not_found"}}'
    assert entry(client, alpha, "not-a-uuid").status_code == 404
    assert participants(migrated_db) == 0


def test_a_closed_meeting_is_409_closed_and_no_write(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    made = meeting(client, alpha)
    closed = client.post(f"/v1/meetings/{made['id']}/close", headers=alpha).json()
    response = entry(client, alpha, made["id"], role="host")
    assert response.status_code == 409
    assert response.json() == {
        "error": {
            "code": "closed",
            "closed_at": closed["closed_at"],
            "closed_by": "consumer",
        }
    }
    assert participants(migrated_db) == 0


def test_a_meeting_whose_term_has_come_is_closed_by_term_and_409(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    term = datetime.now(UTC).replace(microsecond=0) - timedelta(minutes=5)

    async def made() -> UUID:
        engine = make_engine(migrated_db)
        try:
            found, _ = await create_meeting(
                engine, ALPHA, MeetingParams(max_participants=2, closes_at=term)
            )
            return found.id
        finally:
            await engine.dispose()

    meeting_id = asyncio.run(made())
    response = entry(client, alpha, str(meeting_id))
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "closed", "closed_at": instant(term), "closed_by": "term"}
    }
    assert rows(migrated_db, "SELECT count(*) FROM events WHERE kind = 'closed'") == 1
    assert participants(migrated_db) == 0


# -- the participant --------------------------------------------------------------


def test_another_role_is_409_role_mismatch_with_the_role_it_has(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    made = meeting(client, alpha)
    assert entry(client, alpha, made["id"], role="participant").status_code == 201
    response = entry(client, alpha, made["id"], role="host")
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "role_mismatch", "role": "participant"}
    }
    assert (
        rows(migrated_db, "SELECT count(*) FROM participants WHERE role = 'host'") == 0
    )


def test_an_entry_again_with_the_same_role_is_201_and_one_participant(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    """Changed by DM-297: the second entry gives the same fields to connect
    by as the first, its room in the address."""
    made = meeting(client, alpha)
    answers = []
    for _ in range(2):
        response = entry(client, alpha, made["id"])
        assert response.status_code == 201
        answers.append(response.json())
    assert participants(migrated_db) == 1
    connects = ("room", "service_url", "xmpp_domain", "muc_domain", "stun_urls")
    first, second = ({k: a[k] for k in connects} for a in answers)
    assert first == second
    assert first["service_url"].endswith(f"?room={made['main_room_id']}")


# -- entry times ---------------------------------------------------------------------


@pytest.mark.parametrize("role", ["host", "participant"])
def test_entry_times_by_role(
    client: TestClient, alpha: dict[str, str], migrated_db: str, role: str
) -> None:
    opens = later(hours=1)
    other = "participant" if role == "host" else "host"
    made = meeting(
        client,
        alpha,
        **{f"{role}_entry_from": opens, f"{other}_entry_from": later(minutes=-5)},
    )
    early = entry(client, alpha, made["id"], participant_id="a", role=role)
    assert early.status_code == 409
    assert early.json() == {"error": {"code": "too_early", "opens_at": opens}}
    assert (
        entry(client, alpha, made["id"], participant_id="b", role=other).status_code
        == 201
    )
    assert participants(migrated_db) == 1
    open_now = meeting(client, alpha)
    assert (
        entry(client, alpha, open_now["id"], participant_id="c", role=role).status_code
        == 201
    )


def test_the_refusals_come_in_the_order_of_the_api(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    """Where two refusals hold at once, the earlier of API v1 4 answers:
    ``role_mismatch`` before ``too_early``, ``too_early`` before ``full``."""
    made = meeting(client, alpha, max_participants=1)
    room = made["main_room_id"]
    assert entry(client, alpha, made["id"], participant_id="p-1").status_code == 201
    moved(migrated_db, made["id"], room, "p-1", "entered", datetime.now(UTC))
    opens = later(hours=1)
    changed = client.patch(
        f"/v1/meetings/{made['id']}",
        json={"host_entry_from": opens, "participant_entry_from": opens},
        headers=alpha,
    )
    assert changed.status_code == 200
    mismatch = entry(client, alpha, made["id"], participant_id="p-1", role="host")
    assert mismatch.json() == {
        "error": {"code": "role_mismatch", "role": "participant"}
    }
    early = entry(client, alpha, made["id"], participant_id="p-2")
    assert early.json() == {"error": {"code": "too_early", "opens_at": opens}}
    assert participants(migrated_db) == 1


# -- the limit ----------------------------------------------------------------------


def test_the_limit_counts_the_participants_inside_now(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    made = meeting(client, alpha, max_participants=2)
    room = made["main_room_id"]
    now = datetime.now(UTC).replace(microsecond=0)
    for pid in ("p-1", "p-2"):
        assert entry(client, alpha, made["id"], participant_id=pid).status_code == 201
        moved(migrated_db, made["id"], room, pid, "entered", now)
    full = entry(client, alpha, made["id"], participant_id="p-3")
    assert full.status_code == 409
    assert full.json() == {"error": {"code": "full", "max_participants": 2}}
    assert participants(migrated_db) == 2
    assert entry(client, alpha, made["id"], participant_id="p-1").status_code == 201
    assert (
        entry(client, alpha, made["id"], participant_id="h", role="host").status_code
        == 201
    )
    moved(migrated_db, made["id"], room, "p-2", "left", now + timedelta(seconds=5))
    assert entry(client, alpha, made["id"], participant_id="p-3").status_code == 201


def test_the_last_movement_is_the_latest_by_the_time_of_the_fact(
    client: TestClient, alpha: dict[str, str], migrated_db: str
) -> None:
    """A ``left`` that comes late but happened before the ``entered`` does not
    take the participant out."""
    made = meeting(client, alpha, max_participants=1)
    room = made["main_room_id"]
    now = datetime.now(UTC).replace(microsecond=0)
    assert entry(client, alpha, made["id"], participant_id="p-1").status_code == 201
    moved(migrated_db, made["id"], room, "p-1", "entered", now)
    moved(migrated_db, made["id"], room, "p-1", "left", now - timedelta(minutes=1))
    full = entry(client, alpha, made["id"], participant_id="p-2")
    assert full.status_code == 409
    assert full.json()["error"]["code"] == "full"


def test_two_entries_for_the_last_place_both_get_a_token(
    app: ASGIApp, alpha: dict[str, str], migrated_db: str
) -> None:
    """Entry is a check, not a place held: the hard limit is Jitsi's."""
    with TestClient(app) as client:
        made = meeting(client, alpha, max_participants=1)

    async def go() -> list[httpx.Response]:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://m") as c:
            return list(
                await asyncio.gather(
                    *(
                        c.post(
                            f"/v1/meetings/{made['id']}/entries",
                            json={
                                "participant_id": pid,
                                "role": "participant",
                                "display_name": NAME,
                            },
                            headers=alpha,
                        )
                        for pid in ("p-1", "p-2")
                    )
                )
            )

    assert [r.status_code for r in asyncio.run(go())] == [201, 201]
    assert participants(migrated_db) == 2


def test_an_entry_waits_for_a_close_in_progress_and_is_409(
    app: ASGIApp, alpha: dict[str, str], migrated_db: str
) -> None:
    with TestClient(app) as client:
        made = meeting(client, alpha)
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
                await lock_meeting(closer, UUID(made["id"]))
                await closer.execute(
                    text(
                        "UPDATE meetings SET closed_at = :t, closed_by = 'host'"
                        " WHERE id = :m"
                    ),
                    {"t": when, "m": made["id"]},
                )
                racing = asyncio.create_task(
                    c.post(
                        f"/v1/meetings/{made['id']}/entries",
                        json={
                            "participant_id": "p-1",
                            "role": "participant",
                            "display_name": NAME,
                        },
                        headers=alpha,
                    )
                )
                deadline = asyncio.get_running_loop().time() + LOCK_WAIT_S
                while asyncio.get_running_loop().time() < deadline:
                    async with engine.connect() as watcher:
                        waiting = await watcher.scalar(
                            text(
                                "SELECT count(*) FROM pg_stat_activity WHERE"
                                " datname = current_database()"
                                " AND wait_event_type = 'Lock'"
                            )
                        )
                    if waiting:
                        break
                    await asyncio.sleep(0.02)
                else:
                    pytest.fail("the entry did not wait on the meeting")
                await closer.commit()
                return await racing
        finally:
            await engine.dispose()

    response = asyncio.run(go())
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "closed", "closed_at": instant(when), "closed_by": "host"}
    }
    assert participants(migrated_db) == 0


# -- the name and the token go nowhere else (par0 10) ------------------------------


def test_a_display_name_is_nowhere_but_in_the_token(
    client: TestClient,
    alpha: dict[str, str],
    migrated_db: str,
    settings: Settings,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Not in the database, not in a log line, not in a refusal; the token
    and the signing secret are not logged either."""
    with caplog.at_level(logging.DEBUG):
        made = meeting(
            client, alpha, max_participants=1, participant_entry_from=later(hours=1)
        )
        bodies = [
            entry(client, alpha, made["id"], participant_id="p-1").text,
            entry(client, alpha, made["id"], participant_id="h", role="host").text,
            entry(
                client, alpha, made["id"], participant_id="h", role="participant"
            ).text,
            entry(client, alpha, made["id"], display_name=NAME + "\n").text,
            entry(client, alpha, str(uuid4())).text,
        ]
        token = json.loads(bodies[1])["token"]

    assert token
    dump = asyncio.run(_dump(migrated_db))
    assert dump
    logged = "\n".join(r.getMessage() + repr(r.__dict__) for r in caplog.records)
    assert caplog.records
    for place in (dump, logged, "\n".join(bodies[:1] + bodies[2:])):
        assert "Marker" not in place
    assert token not in logged
    assert token.split(".")[2] not in logged
    assert settings.jwt_secret.get_secret_value() not in logged


async def _dump(url: str) -> str:
    engine = make_engine(url)
    try:
        async with engine.connect() as conn:
            found = []
            for table in ("meetings", "rooms", "participants", "events"):
                result = await conn.execute(
                    text(f"SELECT row_to_json(t)::text FROM {table} t")  # noqa: S608
                )
                found += [str(row[0]) for row in result]
            return "\n".join(found)
    finally:
        await engine.dispose()


def test_a_database_out_of_reach_is_503(
    unreachable_url: str, settings: Settings, keys: Keys
) -> None:
    served = create_app(settings, unreachable_url, keys.file)
    with TestClient(served) as client:
        response = entry(
            client, {"Authorization": f"Bearer {keys.alpha}"}, str(uuid4())
        )
    assert response.status_code == 503
    assert response.json() == {"error": {"code": "unavailable"}}
