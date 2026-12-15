"""The entry token of meet: a short-lived JWT, HS256, in the form prosody's
``mod_auth_token`` and ``mod_token_affiliation`` take (DM-170; the bodies of
``jitsi-meet@f6e06d3``, ``token/util.lib.lua`` and ``luajwtjitsi.lib.lua``).

* ``iss`` -- ``JWT_APP_ID``: prosody accepts the issuers of its ``app_id``.
* ``aud`` -- ``JWT_AUDIENCE``: required by prosody; any, unless narrowed.
* ``sub`` -- ``JWT_XMPP_DOMAIN``: the XMPP domain of the stack, required while
  prosody verifies domains (its default).
* ``room`` -- the Jitsi room: meet's main room id, lower case (prosody lowers
  the claim too).
* ``iat``, ``exp`` -- ``exp = iat + ENTRY_TOKEN_TTL_S``. No ``nbf``: prosody
  checks ``nbf`` and ``exp`` without leeway, and a ``nbf`` would refuse a
  fresh token wherever prosody's clock is behind meet's.
* ``context.user`` -- ``id`` (the consumer's opaque participant id), ``name``
  (the display name, which lives only here, par0 3 item 5) and, for a host
  only, ``moderator: true``, which makes the host the room's owner.

The three constants are the values the Jitsi stack (DM-178) gives prosody as
``JWT_APP_ID``, ``JWT_ACCEPTED_AUDIENCES`` and ``XMPP_DOMAIN``; they live here
only. The signing secret is ``MEET_JWT_SECRET`` on both sides.

What a client connects to the stack with (DM-297), given with every entry:
the XMPP domain (``JWT_XMPP_DOMAIN``), the domain of the rooms
(``XMPP_MUC_DOMAIN``, the stack's ``XMPP_MUC_DOMAIN``) and the port of the
stack's own STUN, coturn's (``STUN_PORT``: its ``--listening-port``, published
as it is, and prosody's ``TURN_PORT``). They live here only too;
``ci/check_config.py`` checks the compose file against all of them.
"""

import base64
import hashlib
import hmac
import json
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta

JWT_APP_ID = "meet"
JWT_AUDIENCE = "meet"
JWT_XMPP_DOMAIN = "meet.jitsi"
XMPP_MUC_DOMAIN = "muc.meet.jitsi"
STUN_PORT = 3478
ENTRY_TOKEN_TTL_S = 300
HEADER = {"alg": "HS256", "typ": "JWT"}


def _segment(part: Mapping[str, object]) -> str:
    raw = json.dumps(part, separators=(",", ":"), ensure_ascii=False).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def sign(claims: Mapping[str, object], secret: str) -> str:
    """``claims`` as a JWT signed HS256 with ``secret`` (RFC 7515, 7519)."""
    signed = f"{_segment(HEADER)}.{_segment(claims)}"
    mac = hmac.new(secret.encode(), signed.encode(), hashlib.sha256).digest()
    return f"{signed}.{base64.urlsafe_b64encode(mac).rstrip(b'=').decode()}"


def entry_token(
    *,
    secret: str,
    room: str,
    participant_id: str,
    display_name: str,
    host: bool,
    now: datetime | None = None,
) -> tuple[str, datetime]:
    """The entry token for one participant into ``room``, and when it ends."""
    issued = (now or datetime.now(UTC)).replace(microsecond=0)
    expires = issued + timedelta(seconds=ENTRY_TOKEN_TTL_S)
    user: dict[str, object] = {"id": participant_id, "name": display_name}
    if host:
        user["moderator"] = True
    claims: dict[str, object] = {
        "iss": JWT_APP_ID,
        "aud": JWT_AUDIENCE,
        "sub": JWT_XMPP_DOMAIN,
        "room": room.lower(),
        "iat": int(issued.timestamp()),
        "exp": int(expires.timestamp()),
        "context": {"user": user},
    }
    return sign(claims, secret), expires
