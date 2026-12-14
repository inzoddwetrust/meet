"""The internal path of meet: prosody -> app (DM-179).

prosody calls it from inside the stack -- ``mod_reservations`` before it makes
a conference, meet's own module ``mod_meet`` on every movement of a person and
when a room is destroyed. No consumer is named here: the meeting and its
consumer come from the base, by the main room.

It is not part of API v1 and is never reached through the machine's edge,
three ways (the gate's answer of DM-179, item 1):

* the public route ``api`` opens only ``/v1/`` (``only: true``, contract 3
  rule 82) -- the edge answers anything else itself;
* a request through the edge carries ``X-Forwarded-For``, which the edge sets
  always: such a request is refused;
* the caller shows ``MEET_PROSODY_SECRET`` in ``X-Meet-Prosody``, compared in
  constant time.

Any of the three failing answers ``404 not_found``, the body of a path that is
not there. The secret is never written to the log.
"""

import hmac
import logging
from typing import Annotated, Literal
from urllib.parse import parse_qs
from uuid import UUID

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictStr,
    ValidationError,
)
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from app.store import (
    MeetingClosed,
    NotMeet,
    TooEarlyForAll,
    jitsi_event,
    reserve,
    room_destroyed,
)

logger = logging.getLogger(__name__)

PROSODY_HEADER = "x-meet-prosody"
PREFIX = "/internal/prosody"


class NotHereError(Exception):
    """The internal path refuses: as a path that is not there."""


def _not_found() -> JSONResponse:
    return JSONResponse({"error": {"code": "not_found"}}, status_code=404)


async def prosody(request: Request) -> None:
    """The dependency of every internal route: from inside, with the secret."""
    if "x-forwarded-for" in request.headers:
        raise NotHereError
    secret: bytes = request.app.state.prosody_secret
    given = request.headers.get(PROSODY_HEADER, "").encode()
    if not given or not hmac.compare_digest(given, secret):
        raise NotHereError


Prosody = Annotated[None, Depends(prosody)]


def _engine(request: Request) -> AsyncEngine:
    engine: AsyncEngine = request.app.state.engine
    return engine


def _room(name: str) -> UUID | None:
    """A room of meet named by a node of Jitsi, or ``None``."""
    try:
        return UUID(name)
    except ValueError:
        return None


router = APIRouter(prefix=PREFIX)


# -- mod_reservations -----------------------------------------------------------


@router.post("/conference")
async def conference(_: Prosody, request: Request) -> JSONResponse:
    """``POST <prefix>/conference`` of ``mod_reservations``: a form of
    ``name``, ``start_time``, ``mail_owner``. The answer has every field the
    module requires (``name``, ``id``, ``mail_owner``, ``start_time``,
    ``duration``) or a code and ``message`` -- a machine code, no phrase."""
    form = parse_qs((await request.body()).decode("utf-8", "replace"))
    name = (form.get("name") or [""])[0]
    room = _room(name)
    if room is None:
        return JSONResponse({"message": "not_found"}, status_code=404)
    try:
        reservation = await reserve(_engine(request), room)
    except NotMeet:
        return JSONResponse({"message": "not_found"}, status_code=404)
    except MeetingClosed:
        return JSONResponse({"message": "closed"}, status_code=409)
    except TooEarlyForAll:
        return JSONResponse({"message": "too_early"}, status_code=409)
    return JSONResponse(
        {
            "id": str(reservation.room_id),
            "name": name,
            "mail_owner": (form.get("mail_owner") or [""])[0],
            "start_time": (form.get("start_time") or [""])[0],
            "duration": reservation.duration_s,
        }
    )


@router.delete("/conference/{conference_id}")
async def conference_ended(conference_id: str, _: Prosody) -> JSONResponse:
    """``DELETE`` of ``mod_reservations`` when a conference ends: nothing to
    change -- what ended it comes from ``mod_meet`` (``/destroyed``)."""
    return JSONResponse({})


# -- mod_meet -------------------------------------------------------------------


class Movement(BaseModel):
    """A person entered or left a room, as ``mod_meet`` saw it."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["entered", "left"]
    room: StrictStr
    main_room: StrictStr
    participant_id: Annotated[StrictStr, Field(min_length=1, max_length=128)]
    at: AwareDatetime
    key: Annotated[StrictStr, Field(min_length=1, max_length=200)]


class Destroyed(BaseModel):
    """A room prosody destroyed, and its reason if any."""

    model_config = ConfigDict(extra="forbid")

    room: StrictStr
    reason: StrictStr | None = None
    at: AwareDatetime


def _invalid_room(name: str) -> JSONResponse:
    """A room name of Jitsi meet cannot read as a room of its own: loud."""
    logger.error(
        "prosody named a room that is no room of meet",
        extra={"event": "prosody.room_unread", "ctx": {"room": name[:200]}},
    )
    return JSONResponse(
        {"error": {"code": "invalid", "field": "room"}}, status_code=422
    )


def _form_error(error: ValidationError) -> JSONResponse:
    location = error.errors()[0].get("loc", ()) if error.errors() else ()
    field = str(location[0]) if location else "body"
    return JSONResponse({"error": {"code": "invalid", "field": field}}, status_code=422)


# The bodies are read here, after ``prosody``: a body out of form from a caller
# that is not prosody answers 404 like the rest, never the 401 or 422 of API v1.


@router.post("/events")
async def events(_: Prosody, request: Request) -> JSONResponse:
    try:
        body = Movement.model_validate_json(await request.body())
    except ValidationError as error:
        return _form_error(error)
    room, main_room = _room(body.room), _room(body.main_room)
    if room is None:
        return _invalid_room(body.room)
    if main_room is None:
        return _invalid_room(body.main_room)
    try:
        written = await jitsi_event(
            _engine(request),
            main_room,
            room,
            body.participant_id,
            body.kind,
            body.at,
            body.key,
        )
    except NotMeet:
        return _not_found()
    except MeetingClosed as closed:
        return JSONResponse(
            {
                "error": {
                    "code": "closed",
                    "closed_at": closed.closed_at.isoformat(),
                    "closed_by": closed.closed_by,
                }
            },
            status_code=409,
        )
    except IntegrityError:
        # a participant meet never issued an entry to: no fact of meet's
        return JSONResponse({"error": {"code": "unknown_participant"}}, status_code=409)
    return JSONResponse({"event_id": str(written)})


@router.post("/destroyed")
async def destroyed(_: Prosody, request: Request) -> JSONResponse:
    try:
        body = Destroyed.model_validate_json(await request.body())
    except ValidationError as error:
        return _form_error(error)
    room = _room(body.room)
    if room is None:
        return _invalid_room(body.room)
    meeting = await room_destroyed(_engine(request), room, body.reason, body.at)
    # Which room, the reason Jitsi gave, whether the meeting is closed now
    # (FIX of DM-179): no person and no secret in it.
    logger.info(
        "prosody destroyed room %s",
        room,
        extra={
            "event": "prosody.room_destroyed",
            "ctx": {
                "room": str(room),
                "reason": body.reason,
                "main_room": meeting is not None,
                "closed_by": None if meeting is None else meeting.closed_by,
            },
        },
    )
    return JSONResponse(
        {
            "closed_at": None
            if meeting is None or meeting.closed_at is None
            else meeting.closed_at.isoformat(),
            "closed_by": None if meeting is None else meeting.closed_by,
        }
    )


async def _not_here(_: Request, error: Exception) -> JSONResponse:
    if not isinstance(error, NotHereError):
        raise error
    return _not_found()


def install_internal(app: FastAPI, prosody_secret: str) -> None:
    """Mount the internal path on ``app`` with the secret prosody shows."""
    app.state.prosody_secret = prosody_secret.encode()
    app.include_router(router)
    app.add_exception_handler(NotHereError, _not_here)
