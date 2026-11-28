"""API v1 of meet: meetings -- create, read, change, close (API v1 1.0, 3);
entries -- a short-lived token to enter a meeting (API v1 4).

Every request names its consumer by ``Authorization: Bearer <key>``; the key
resolves to the consumer (``app.consumers``) or the request is ``401``. A
meeting of another consumer answers exactly as one that does not exist:
``404``, the same body, the same single query (API v1 1).

Every refusal has one body -- ``{"error": {"code": <code>, ...facts}}`` -- with
a machine code and facts, never a phrase for a person (API v1 2): the
refusals of the endpoints, the form of a body (``422 invalid`` with
``field``), a path or method meet has not (``404 not_found``), a database meet
cannot reach (``503 unavailable``). The framework's own error body never goes
out. The order: the key, the form, the meeting, its state -- a request with a
bad key learns nothing else, not even about the form of its body.
"""

import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    field_validator,
)
from sqlalchemy.exc import InterfaceError, OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import Settings
from app.consumers import Consumers
from app.entry_token import entry_token
from app.store import (
    CreationKeyReused,
    Full,
    Meeting,
    MeetingClosed,
    MeetingParams,
    RoleMismatch,
    TooEarly,
    close_meeting,
    create_meeting,
    get_meeting,
    issue_entry,
    update_meeting,
)

# The largest value of the integer column ``max_participants``.
MAX_PARTICIPANTS = 2_147_483_647
BODY = "body"


class RefusalError(Exception):
    """A refusal of the API: its status, its code, its facts."""

    def __init__(self, status: int, code: str, **facts: object) -> None:
        super().__init__(code)
        self.status = status
        self.code = code
        self.facts = facts


def _error(status: int, code: str, **facts: object) -> JSONResponse:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    return JSONResponse(
        {"error": {"code": code, **facts}}, status_code=status, headers=headers
    )


def instant(value: datetime) -> str:
    """RFC 3339 in UTC with ``Z``; the fraction of a second only if any."""
    utc = value.astimezone(UTC)
    text = utc.strftime("%Y-%m-%dT%H:%M:%S")
    if utc.microsecond:
        text += f".{utc.microsecond:06d}"
    return text + "Z"


def _text_only(value: object) -> object:
    """A time comes as RFC 3339 text: a number is not a time here."""
    if not isinstance(value, str):
        raise ValueError("a time is RFC 3339 text")
    return value


Instant = Annotated[AwareDatetime, BeforeValidator(_text_only)]
Limit = Annotated[StrictInt, Field(ge=1, le=MAX_PARTICIPANTS)]
CreationKey = Annotated[StrictStr, Field(min_length=1, max_length=128)]


class CreateBody(BaseModel):
    """The body of ``POST /v1/meetings`` (API v1 3.1)."""

    model_config = ConfigDict(extra="forbid")

    closes_at: Instant
    max_participants: Limit
    wait_for_host: StrictBool = True
    host_entry_from: Instant | None = None
    participant_entry_from: Instant | None = None
    creation_key: CreationKey | None = None


class ChangeBody(BaseModel):
    """The body of ``PATCH /v1/meetings/{id}``: any of the parameters (API v1
    3.3). ``null`` takes off an entry time; it is no value of the others."""

    model_config = ConfigDict(extra="forbid")

    closes_at: Instant | None = None
    max_participants: Limit | None = None
    wait_for_host: StrictBool | None = None
    host_entry_from: Instant | None = None
    participant_entry_from: Instant | None = None

    @field_validator("closes_at", "max_participants", "wait_for_host", mode="before")
    @classmethod
    def _not_null(cls, value: object) -> object:
        if value is None:
            raise ValueError("has a value, never null")
        return value


def _no_control(value: str) -> str:
    """A display name holds no control character (Unicode ``Cc``)."""
    if any(unicodedata.category(c) == "Cc" for c in value):
        raise ValueError("a display name holds no control character")
    return value


ParticipantId = Annotated[StrictStr, Field(min_length=1, max_length=128)]
DisplayName = Annotated[
    StrictStr, Field(min_length=1, max_length=100), AfterValidator(_no_control)
]


class EntryBody(BaseModel):
    """The body of ``POST /v1/meetings/{id}/entries`` (API v1 4). The display
    name goes into the token and nowhere else: not to the database, not to
    the log, not into a refusal (a ``422`` names the field, not the value)."""

    model_config = ConfigDict(extra="forbid")

    participant_id: ParticipantId
    role: Literal["host", "participant"]
    display_name: DisplayName


@dataclass(frozen=True)
class EntrySigning:
    """What the app signs entries with and sends clients to."""

    secret: str
    service_url: str


def meeting_json(meeting: Meeting) -> dict[str, object]:
    """A meeting as API v1 3 gives it."""
    params = meeting.params
    return {
        "id": str(meeting.id),
        "created_at": instant(meeting.created_at),
        "closes_at": instant(params.closes_at),
        "max_participants": params.max_participants,
        "wait_for_host": params.wait_for_host,
        "host_entry_from": _maybe(params.host_entry_from),
        "participant_entry_from": _maybe(params.participant_entry_from),
        "closed_at": _maybe(meeting.closed_at),
        "closed_by": meeting.closed_by,
        "main_room_id": str(meeting.main_room_id),
    }


def _maybe(value: datetime | None) -> str | None:
    return None if value is None else instant(value)


def consumer_of(request: Request) -> str | None:
    """The consumer whose key the request carries, or ``None``."""
    header = request.headers.get("authorization", "")
    scheme, _, key = header.strip().partition(" ")
    key = key.strip()
    if scheme.lower() != "bearer" or not key:
        return None
    consumers: Consumers = request.app.state.consumers
    return consumers.resolve(key)


async def consumer(request: Request) -> str:
    """The dependency of every endpoint: the consumer, or ``401``."""
    found = consumer_of(request)
    if found is None:
        raise RefusalError(401, "unauthorized")
    return found


Consumer = Annotated[str, Depends(consumer)]


def _engine(request: Request) -> AsyncEngine:
    engine: AsyncEngine = request.app.state.engine
    return engine


def _meeting_id(text: str) -> UUID:
    """The meeting the path names; a path that names none is ``404``."""
    try:
        return UUID(text)
    except ValueError:
        raise RefusalError(404, "not_found") from None


def _future(name: str, value: datetime | None) -> None:
    if value is not None and value <= datetime.now(UTC):
        raise RefusalError(422, "invalid", field=name)


router = APIRouter(prefix="/v1")


@router.post("/meetings")
async def create(body: CreateBody, who: Consumer, request: Request) -> JSONResponse:
    _future("closes_at", body.closes_at)
    params = MeetingParams(
        max_participants=body.max_participants,
        closes_at=body.closes_at,
        wait_for_host=body.wait_for_host,
        host_entry_from=body.host_entry_from,
        participant_entry_from=body.participant_entry_from,
    )
    try:
        meeting, created = await create_meeting(
            _engine(request), who, params, body.creation_key
        )
    except CreationKeyReused:
        raise RefusalError(409, "creation_key_reused") from None
    return JSONResponse(meeting_json(meeting), status_code=201 if created else 200)


@router.get("/meetings/{meeting_id}")
async def read(meeting_id: str, who: Consumer, request: Request) -> JSONResponse:
    meeting = await get_meeting(_engine(request), who, _meeting_id(meeting_id))
    if meeting is None:
        raise RefusalError(404, "not_found")
    return JSONResponse(meeting_json(meeting))


@router.patch("/meetings/{meeting_id}")
async def change(
    meeting_id: str, body: ChangeBody, who: Consumer, request: Request
) -> JSONResponse:
    changes: Mapping[str, object] = body.model_dump(exclude_unset=True)
    _future("closes_at", body.closes_at)
    try:
        meeting = await update_meeting(
            _engine(request), who, _meeting_id(meeting_id), changes
        )
    except MeetingClosed as closed:
        raise RefusalError(
            409,
            "closed",
            closed_at=instant(closed.closed_at),
            closed_by=closed.closed_by,
        ) from None
    if meeting is None:
        raise RefusalError(404, "not_found")
    return JSONResponse(meeting_json(meeting))


@router.post("/meetings/{meeting_id}/close")
async def close(meeting_id: str, who: Consumer, request: Request) -> JSONResponse:
    meeting = await close_meeting(
        _engine(request), who, _meeting_id(meeting_id), "consumer", datetime.now(UTC)
    )
    if meeting is None:
        raise RefusalError(404, "not_found")
    return JSONResponse(meeting_json(meeting))


@router.post("/meetings/{meeting_id}/entries")
async def enter(
    meeting_id: str, body: EntryBody, who: Consumer, request: Request
) -> JSONResponse:
    try:
        room = await issue_entry(
            _engine(request),
            who,
            _meeting_id(meeting_id),
            body.participant_id,
            body.role,
        )
    except MeetingClosed as closed:
        raise RefusalError(
            409,
            "closed",
            closed_at=instant(closed.closed_at),
            closed_by=closed.closed_by,
        ) from None
    except RoleMismatch as mismatch:
        raise RefusalError(409, "role_mismatch", role=mismatch.role) from None
    except TooEarly as early:
        raise RefusalError(409, "too_early", opens_at=instant(early.opens_at)) from None
    except Full as full:
        raise RefusalError(
            409, "full", max_participants=full.max_participants
        ) from None
    if room is None:
        raise RefusalError(404, "not_found")
    signing: EntrySigning = request.app.state.entry_signing
    token, expires = entry_token(
        secret=signing.secret,
        room=str(room),
        participant_id=body.participant_id,
        display_name=body.display_name,
        host=body.role == "host",
    )
    return JSONResponse(
        {
            "token": token,
            "expires_at": instant(expires),
            "service_url": signing.service_url,
            "room": str(room),
        },
        status_code=201,
    )


async def _refused(_: Request, error: Exception) -> JSONResponse:
    if not isinstance(error, RefusalError):
        raise error
    return _error(error.status, error.code, **error.facts)


async def _invalid(request: Request, error: Exception) -> JSONResponse:
    """A body out of form: ``422 invalid`` with the field -- after the key,
    which the framework checks only for a body it could read."""
    if consumer_of(request) is None:
        return _error(401, "unauthorized")
    if not isinstance(error, RequestValidationError):
        raise error
    errors = error.errors()
    field = BODY
    if errors:
        location = errors[0].get("loc", ())
        if (
            len(location) > 1
            and location[0] == BODY
            and isinstance(location[1], str)
            and errors[0].get("type") != "json_invalid"
        ):
            field = location[1]
    return _error(422, "invalid", field=field)


async def _absent(_: Request, error: Exception) -> JSONResponse:
    """A path or method meet has not: ``404 not_found`` -- API v1 has no code
    for a method, and "there is no such thing" is true of both."""
    if not isinstance(error, StarletteHTTPException):
        raise error
    if error.status_code in (404, 405):
        return _error(404, "not_found")
    # Any other refusal of the framework is about the request it could not
    # read (a body it failed to parse): the form, as API v1 2 names it.
    return _error(422, "invalid", field=BODY)


async def _unavailable(_: Request, error: Exception) -> JSONResponse:
    """The database cannot be reached: ``503 unavailable``."""
    return _error(503, "unavailable")


def install_api(app: FastAPI, engine: AsyncEngine, settings: Settings) -> None:
    """Mount API v1 on ``app`` with its engine, what it signs entries with
    and its error bodies."""
    app.state.engine = engine
    app.state.entry_signing = EntrySigning(
        secret=settings.jwt_secret.get_secret_value(),
        service_url=f"https://{settings.public_host}/http-bind",
    )
    app.include_router(router)
    app.add_exception_handler(RefusalError, _refused)
    app.add_exception_handler(RequestValidationError, _invalid)
    app.add_exception_handler(StarletteHTTPException, _absent)
    for unreachable in (OSError, OperationalError, InterfaceError):
        app.add_exception_handler(unreachable, _unavailable)
