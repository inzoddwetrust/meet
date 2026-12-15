"""The stack of meet with Jitsi, up in CI (DM-178).

    python ci/check_stack.py prepare DIR   throwaway values, DIR/stack.env, keys
    python ci/check_stack.py up DIR        build, migrate, every service healthy
    python ci/check_stack.py check DIR     the running stack does what meet needs
    python ci/check_stack.py restart DIR   stop every service, up again, healthy
    python ci/check_stack.py logs DIR      the services' logs (a failed job)
    python ci/check_stack.py down DIR      down, volumes too
    python ci/check_stack.py --selftest    the reading of answers, offline

``check``, on the stack ``up`` made:

* ``app`` answers ``/ready`` with 200;
* ``web`` passes ``/http-bind`` on to prosody;
* ``web`` gives clients the configuration of the stand's test client
  (DM-225): in ``/config.js`` deep linking off, the language Russian, the
  welcome page off, the prejoin page on -- the last assignment of each, as a
  browser applies them (a ``custom-config.js`` of a stand comes last);
* prosody takes the token ``app/entry_token.py`` signs with the stack's
  ``MEET_JWT_SECRET`` -- a BOSH session with ``?token=`` (prosody's
  ``mod_jitsi_session``), then SASL ``ANONYMOUS`` (``mod_auth_token``): the
  answer is ``success``; and refuses -- ``failure`` -- a session without a
  token and one with a token of another secret: the two defects it must
  refuse, run on the live stack every time;
* the prosody modules meet relies on are those of ``jitsi-meet`` at the tag
  ``stable/jitsi-meet_11509`` (``c5bf994``): the image installs its plugins
  from the release's package, and this proves which;
* a client connects by what ``/entries`` gives, as lib-jitsi-meet does
  (DM-297): the address of the signalling with its ``?room=`` and
  ``&token=``, the XMPP domain -- also ``hosts.domain`` of ``/config.js`` --
  and the domain of the rooms of the answer; the chain prosody -> app
  (DM-179) runs on them, and the end for everyone of the host closes the
  meeting only with ``?room=`` in the address; coturn answers STUN Binding
  on the port the answer gives.

The values ``prepare`` writes are made at run time for this job only and are
never printed. The stack's two ports the checks reach -- web and app on the
runner's loopback -- and the secret file of the consumer keys come from
``ci/stack-override.yml``: on a box the machine gives the secret file, and
nothing is reached but through its edge.
"""

import argparse
import hashlib
import http.client
import json
import re
import secrets
import socket
import struct
import subprocess
import sys
import threading
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.entry_token import (  # noqa: E402
    JWT_XMPP_DOMAIN,
    XMPP_MUC_DOMAIN,
    entry_token,
)

PROJECT = "meet-ci"
FILES = ("docker-compose.yml", "ci/stack-override.yml")
WEB = ("127.0.0.1", 18000)
APP = ("127.0.0.1", 18001)
WAIT_S = "600"

BOSH = "http://jabber.org/protocol/httpbind"
SASL = "urn:ietf:params:xml:ns:xmpp-sasl"

# jitsi-meet@c5bf994 (stable/jitsi-meet_11509), resources/prosody-plugins/:
# the modules of the entry token, of reservations, of the end of a meeting
# and of waiting for the host (DM-170, DM-178 comment 1).
PLUGINS = "/prosody-plugins"
MODULES = {
    "mod_auth_token.lua": (
        "ab2b8b5cc8d0123be5ee8dab7465a3f24f0e9447bd0d383441ec79d27e662ed4"
    ),
    "token/util.lib.lua": (
        "84a19508fe4bbe92d3b41b4042254d755aa95db3868b4dbbb5821f4def073b52"
    ),
    "luajwtjitsi.lib.lua": (
        "010d1e69f9b7f69df7114365ca820456914aa60703b6f594003490fad9669874"
    ),
    "mod_jitsi_session.lua": (
        "dce170e50ae3988dba56c2343e24d3b932df3711f8cb85fc9b6ab0b88a07ea37"
    ),
    "mod_token_affiliation.lua": (
        "643408964cdd681a9d997d1548f481c3cc8695d002347f2a86e7b9df5eef50e6"
    ),
    "mod_reservations.lua": (
        "592d9fb09dd7664b3fedeef6ab0767740738621e7bc6caf53eef4be5a0d6d228"
    ),
    "mod_muc_end_meeting.lua": (
        "60fe27a4ffdfed3c6f917229cf2974169a84cecce031810e268775260b7e6943"
    ),
    "mod_end_conference.lua": (
        "df4ce08aa0ba8326f361b456e2f110f57007c21ccaef0589b60b1393f5bde3bf"
    ),
    "mod_muc_wait_for_host.lua": (
        "07e94550394a6f63ff035ca34d92f822d6422ba5091b6e0d51e26dcc76f74787"
    ),
}

SECRETS = (
    "POSTGRES_PASSWORD",
    "MEET_JWT_SECRET",
    "JICOFO_AUTH_PASSWORD",
    "JVB_AUTH_PASSWORD",
    "TURN_SECRET",
    "MEET_PROSODY_SECRET",
)
PLACES = {"MEET_PUBLIC_HOST": "meet.ci.test", "MEET_PUBLIC_IP": "192.0.2.10"}


# -- the stack -------------------------------------------------------------


def compose(folder: Path, *args: str) -> list[str]:
    files = [part for name in FILES for part in ("-f", str(ROOT / name))]
    return [
        "docker",
        "compose",
        "-p",
        PROJECT,
        *files,
        "--env-file",
        str(folder / "stack.env"),
        *args,
    ]


def run(command: list[str], capture: bool = False) -> str:
    """Run ``command`` from the repository; a non-zero exit raises."""
    # docker by its name on PATH, as the runner has it; arguments are ours
    done = subprocess.run(  # noqa: S603
        command, cwd=ROOT, check=False, capture_output=capture, text=True
    )
    if done.returncode != 0:
        raise SystemExit(f"{' '.join(command[:6])} ... exited {done.returncode}")
    return done.stdout if capture else ""


def prepare(folder: Path) -> int:
    folder.mkdir(parents=True, exist_ok=True)
    values = {name: secrets.token_urlsafe(32) for name in SECRETS}
    values.update(PLACES)
    values["MEET_CI_DIR"] = str(folder.resolve())
    env = folder / "stack.env"
    env.write_text("".join(f"{k}={v}\n" for k, v in values.items()), "utf-8")
    env.chmod(0o600)
    keys = folder / "consumer_keys"
    keys.write_text(f"ci:{secrets.token_urlsafe(32)}\n", "utf-8")
    # read by the app's user in its container, another uid than the runner's
    keys.chmod(0o644)
    print(f"throwaway values for the stack in {folder}")
    return 0


# The build arguments the machine gives every build on a box (contract 3
# rule 19; pridem/steps/build.py, build_args): the app's Dockerfile refuses a
# build without them, and compose may not carry them (``args`` is off the
# machine's list of build keys). Fix of DM-178.
BUILD_ARGS = ("PRIMER_RELEASE", "PRIMER_COMMIT")
CI_RELEASE = "ci"


def build_command(folder: Path, commit: str) -> list[str]:
    """``compose build app`` with the build arguments the machine gives."""
    values = {"PRIMER_RELEASE": CI_RELEASE, "PRIMER_COMMIT": commit}
    given = [
        part
        for name in BUILD_ARGS
        for part in ("--build-arg", f"{name}={values[name]}")
    ]
    return compose(folder, "build", *given, "app")


def up(folder: Path) -> int:
    commit = run(["git", "rev-parse", "HEAD"], capture=True).strip()
    run(build_command(folder, commit))
    run(compose(folder, "up", "-d", "--wait", "--wait-timeout", WAIT_S, "db"))
    run(
        compose(
            folder, "run", "--rm", "app", "python", "-m", "alembic", "upgrade", "head"
        )
    )
    run(compose(folder, "up", "-d", "--wait", "--wait-timeout", WAIT_S))
    return 0


def restart(folder: Path) -> int:
    run(compose(folder, "stop"))
    run(compose(folder, "up", "-d", "--wait", "--wait-timeout", WAIT_S))
    return 0


def logs(folder: Path) -> int:
    run(compose(folder, "logs", "--no-color", "--tail", "200"))
    return 0


def down(folder: Path) -> int:
    run(compose(folder, "down", "-v", "--remove-orphans"))
    return 0


# -- reading answers -------------------------------------------------------


def sasl_outcome(answer: str) -> str:
    """``success``, ``failure`` or ``none`` -- the SASL answer in a BOSH body."""
    # the answers of the stack this job started itself
    body = ET.fromstring(answer)  # noqa: S314
    if body.tag != f"{{{BOSH}}}body":
        raise ValueError("not a BOSH body")
    for child in body:
        if child.tag == f"{{{SASL}}}success":
            return "success"
        if child.tag == f"{{{SASL}}}failure":
            return "failure"
    return "none"


def module_problems(listing: str) -> list[str]:
    """What differs between ``sha256sum`` of the modules and the pinned ones."""
    found: dict[str, str] = {}
    for line in listing.splitlines():
        digest, _, path = line.strip().partition("  ")
        if path.startswith(f"{PLUGINS}/"):
            found[path.removeprefix(f"{PLUGINS}/")] = digest
    problems = [
        f"{name}: {found.get(name, 'absent')} is not {digest}"
        for name, digest in MODULES.items()
        if found.get(name) != digest
    ]
    if not found:
        problems.append("no module was read")
    return problems


# -- the client's configuration -----------------------------------------------

# What /config.js of the web must give (DM-225): field -> its value, as
# JavaScript writes it. A field the file does not set, or sets in a form
# this does not read, is a problem -- never the image's default.
CLIENT = {
    "disableDeepLinking": "true",
    "defaultLanguage": "'ru'",
    "welcomePage.disabled": "true",
    "prejoinConfig.enabled": "true",
}
VALUE = r"(true|false|'[^'\n]*'|\"[^\"\n]*\")"
LINE_COMMENT = re.compile(r"^\s*//.*$", re.MULTILINE)


def _assignments(text: str, field: str) -> list[tuple[int, str | None]]:
    """Every place ``config.<field>`` is set in ``text``, by position, with
    the value it gets (``None``: set in a form not read, or an object
    without the key -- which leaves the key undefined)."""
    found: list[tuple[int, str | None]] = []
    owner, _, key = field.rpartition(".")
    flat = re.compile(rf"\bconfig\.{re.escape(field)}\s*=\s*([^;]*);")
    for match in flat.finditer(text):
        value = re.fullmatch(VALUE, match.group(1).strip())
        found.append((match.start(), value.group(1) if value else None))
    if owner:
        whole = re.compile(rf"\bconfig\.{re.escape(owner)}\s*=\s*\{{(.*?)\}};", re.S)
        for match in whole.finditer(text):
            inner = re.search(rf"\b{re.escape(key)}\s*:\s*([^,\n}}]*)", match.group(1))
            value = re.fullmatch(VALUE, inner.group(1).strip()) if inner else None
            found.append((match.start(), value.group(1) if value else None))
    return sorted(found)


def client_problems(text: str) -> list[str]:
    """What differs between ``/config.js`` and the client meet needs."""
    code = LINE_COMMENT.sub("", text)
    problems: list[str] = []
    for field, expected in CLIENT.items():
        places = _assignments(code, field)
        if not places:
            problems.append(f"/config.js: config.{field} is not set")
            continue
        given = places[-1][1]
        if given is None:
            problems.append(f"/config.js: config.{field} is set in a form not read")
        elif given.replace('"', "'") != expected:
            problems.append(f"/config.js: config.{field} is {given}, not {expected}")
    return problems


# -- the checks ------------------------------------------------------------


def request(
    where: tuple[str, int], method: str, path: str, body: str = ""
) -> tuple[int, str]:
    connection = http.client.HTTPConnection(*where, timeout=30)
    try:
        headers = {"Content-Type": "text/xml; charset=utf-8"} if body else {}
        connection.request(method, path, body=body or None, headers=headers)
        response = connection.getresponse()
        return response.status, response.read().decode("utf-8", "replace")
    finally:
        connection.close()


def bosh_sasl(token: str | None) -> str:
    """A BOSH session through web, then SASL ANONYMOUS: prosody's answer."""
    query = f"?token={quote(token)}" if token else ""
    rid = secrets.randbelow(10**9) + 10**6
    status, opened = request(
        WEB,
        "POST",
        f"/http-bind{query}",
        f"<body rid='{rid}' xmlns='{BOSH}' to='{JWT_XMPP_DOMAIN}' xml:lang='en'"
        " wait='10' hold='1' content='text/xml; charset=utf-8' ver='1.6'"
        " xmpp:version='1.0' xmlns:xmpp='urn:xmpp:xbosh'/>",
    )
    if status != 200:
        raise SystemExit(f"BOSH session: HTTP {status}")
    sid = ET.fromstring(opened).get("sid")  # noqa: S314 -- our own stack
    if not sid:
        raise SystemExit("BOSH session: no sid")
    status, answered = request(
        WEB,
        "POST",
        f"/http-bind{query}",
        f"<body rid='{rid + 1}' sid='{sid}' xmlns='{BOSH}'>"
        f"<auth xmlns='{SASL}' mechanism='ANONYMOUS'/></body>",
    )
    if status != 200:
        raise SystemExit(f"BOSH SASL: HTTP {status}")
    return sasl_outcome(answered)


def _env(folder: Path) -> dict[str, str]:
    lines = (folder / "stack.env").read_text("utf-8").splitlines()
    return dict(line.partition("=")[::2] for line in lines if "=" in line)


def check(folder: Path) -> int:
    problems: list[str] = []
    status, _ = request(APP, "GET", "/ready")
    if status != 200:
        problems.append(f"app /ready: HTTP {status}")
    status, _ = request(WEB, "GET", "/http-bind")
    if status != 200:
        problems.append(f"web /http-bind: HTTP {status}")
    status, served = request(WEB, "GET", "/config.js")
    if status != 200:
        problems.append(f"web /config.js: HTTP {status}")
        served = ""
    else:
        found = client_problems(served)
        problems += found
        if not found:
            print(f"web: /config.js gives {', '.join(CLIENT)} as meet needs")

    def token(secret: str) -> str:
        signed, _ = entry_token(
            secret=secret,
            room="ci-room",
            participant_id="ci",
            display_name="ci",
            host=True,
        )
        return signed

    cases = {
        "the token of app": (token(_env(folder)["MEET_JWT_SECRET"]), "success"),
        "no token": (None, "failure"),
        "a token of another secret": (token(secrets.token_urlsafe(32)), "failure"),
    }
    for name, (given, expected) in cases.items():
        outcome = bosh_sasl(given)
        line = f"prosody, {name}: {outcome}"
        print(line)
        if outcome != expected:
            problems.append(f"{line}, not {expected}")

    listing = run(
        compose(
            folder,
            "exec",
            "-T",
            "prosody",
            "sha256sum",
            *(f"{PLUGINS}/{name}" for name in MODULES),
        ),
        capture=True,
    )
    found = module_problems(listing)
    problems += found
    if not found:
        print(f"prosody: {len(MODULES)} modules are those of jitsi-meet c5bf994")
    jicofo = run(compose(folder, "logs", "--no-color", "jicofo"), capture=True)
    problems += jicofo_login_problems(jicofo)
    log = run(compose(folder, "logs", "--no-color", "prosody"), capture=True)
    found = loaded_problems(log)
    problems += found
    if not found:
        print(f"prosody: {', '.join(LOADED)} loaded")
    problems += chain(folder, served)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


# -- the chain prosody -> app (DM-179) ----------------------------------------------

XMPP_CLIENT = "jabber:client"
XMPP_WAIT_S = 30.0
MUC_USER = "http://jabber.org/protocol/muc#user"
# The modules prosody must have loaded, by the lines they write when they are
# (mod_token_affiliation at token_affiliation_log_level = "info"; mod_meet):
# a file in the image is not a module loaded (FIX of DM-179).
# The component is the stack's domain of rooms (DM-297: one place, the
# constant of app/entry_token.py, which ci/check_config.py checks compose by).
LOADED = {
    name: re.compile(rf"{re.escape(XMPP_MUC_DOMAIN)}:{name}\s+info\s+loaded")
    for name in ("meet", "token_affiliation")
}


def own_presence(element: ET.Element) -> tuple[str, str, str]:
    """(type, affiliation, role) of a presence the room sent about oneself."""
    item = element.find(f"{{{MUC_USER}}}x/{{{MUC_USER}}}item")
    return (
        element.get("type") or "available",
        "" if item is None else item.get("affiliation") or "",
        "" if item is None else item.get("role") or "",
    )


def entry_roles(nick: str, answer: ET.Element) -> tuple[str, str]:
    """(affiliation, role) of an entry; a presence of type error is a
    refusal, never an entry."""
    kind, affiliation, role = own_presence(answer)
    if kind == "error":
        refusal = ET.tostring(answer)[:300]
        raise SystemExit(f"XMPP: the room refused {nick}: {refusal!r}")
    return affiliation, role


# jicofo's own login is off (FIX 2 of DM-179): it writes the second line
# (JicofoServices.kt:209, jicofo 1233), never the first (:193).
JICOFO_LOGIN_ON = "Starting authentication service"
JICOFO_LOGIN_OFF = "Authentication service disabled."
JINGLE = "urn:xmpp:jingle:1"
# Without jicofo's signal that it went through a participant, its roles are
# watched this long: the run of 14.12 saw jicofo reach a participant ~15 s
# after its entry (03:42:54 -> 03:43:09).
WATCH_S = 40.0


def jicofo_login_problems(log: str) -> list[str]:
    """jicofo's own login: the line of it off is there, of it on is not."""
    problems = []
    if JICOFO_LOGIN_ON in log:
        problems.append("jicofo: its own login is on")
    if JICOFO_LOGIN_OFF not in log:
        problems.append("jicofo: no line of its login off")
    return problems


def is_session_initiate(element: ET.Element) -> bool:
    """jicofo inviting a participant to the conference: it went through it."""
    jingle = element.find(f"{{{JINGLE}}}jingle")
    return (
        element.tag == f"{{{XMPP_CLIENT}}}iq"
        and element.get("type") == "set"
        and jingle is not None
        and jingle.get("action") == "session-initiate"
    )


def participant_problems(roles: list[tuple[str, str, str]]) -> list[str]:
    """Every role a participant was given: never a moderator; seen at all."""
    if not roles:
        return ["a participant: no presence of it seen"]
    return [
        f"a participant was made {role} ({affiliation})"
        for _, affiliation, role in roles
        if role == "moderator" or affiliation in ("owner", "admin")
    ]


def loaded_problems(log: str) -> list[str]:
    """The modules of LOADED whose line of loading is not in prosody's log."""
    return [
        f"prosody: module {name} not loaded"
        for name, line in LOADED.items()
        if not line.search(log)
    ]


# -- what an entry connects by (DM-297) -----------------------------------------

BOSH_PATH = "/http-bind"
# STUN Binding (RFC 5389) to coturn on the runner's published port, after
# ``up --wait`` found every service healthy. UDP may lose a datagram: the
# request is sent again with the same transaction id, a bounded number of
# times; the first answer decides, no answer after the last try is a problem.
STUN_ADDRESS = "127.0.0.1"
STUN_ATTEMPTS = 5
STUN_TIMEOUT_S = 2.0
STUN_COOKIE = 0x2112A442
BINDING_REQUEST = 0x0001
BINDING_SUCCESS = 0x0101
BINDING_ERROR = 0x0111
XOR_MAPPED_ADDRESS = 0x0020


def signalling_path(service_url: str) -> str:
    """The path and query of ``service_url``: what web is asked at."""
    parts = urlsplit(service_url)
    return f"{parts.path}?{parts.query}" if parts.query else parts.path


def with_token(address: str, token: str) -> str:
    """``address`` with the token, as lib-jitsi-meet adds it: ``&token=`` to
    an address with a query, ``?token=`` to one without."""
    return f"{address}{'&' if '?' in address else '?'}token={quote(token)}"


def _stun_url(host: str) -> re.Pattern[str]:
    return re.compile(rf"stun:{re.escape(host.lower())}:([0-9]{{1,5}})")


def connection_problems(given: dict[str, object], host: str) -> list[str]:
    """What is wrong with the fields of an entry a client connects by, for a
    stack at ``host``: the address -- ``https``, the host in lower case,
    ``/http-bind``, the query exactly ``room=<room>``; the room in lower
    case; both domains given; one STUN of the host. That the domains, the
    address and the port are the stack's own is proved by connecting."""
    problems: list[str] = []
    room = given.get("room")
    if not isinstance(room, str) or not room or room != room.lower():
        problems.append(f"room {room!r} is not a name in lower case")
    url = given.get("service_url")
    parts = urlsplit(url if isinstance(url, str) else "")
    expected = ("https", host.lower(), BOSH_PATH)
    if (parts.scheme, parts.netloc, parts.path) != expected or parts.fragment:
        problems.append(f"service_url {url!r} is not https://{host.lower()}/http-bind")
    query = parse_qs(parts.query, keep_blank_values=True)
    if query != {"room": [room]}:
        problems.append(f"service_url {url!r} does not carry exactly ?room={room}")
    for field in ("xmpp_domain", "muc_domain"):
        value = given.get(field)
        if not isinstance(value, str) or not value:
            problems.append(f"{field} {value!r} is no domain")
    if stun_port(given, host) is None:
        urls = given.get("stun_urls")
        problems.append(f"stun_urls {urls!r} is not one stun:{host.lower()}:<port>")
    return problems


def stun_port(given: dict[str, object], host: str) -> int | None:
    """The port of the one STUN of ``host`` an entry gives, or ``None``."""
    urls = given.get("stun_urls")
    if not isinstance(urls, list) or len(urls) != 1 or not isinstance(urls[0], str):
        return None
    found = _stun_url(host).fullmatch(urls[0])
    port = int(found.group(1)) if found else 0
    return port if 0 < port < 65536 else None


def client_domain_problems(text: str, domain: str) -> list[str]:
    """``/config.js`` of web: its ``hosts.domain`` -- a literal in the
    image's template whatever ``ENABLE_SUBDOMAINS`` is -- is the XMPP domain
    an entry gives. ``hosts.muc`` and ``bosh`` are expressions there, not
    read: the chain proves them by connecting."""
    places = _assignments(LINE_COMMENT.sub("", text), "hosts.domain")
    if not places:
        return ["/config.js: config.hosts.domain is not set"]
    given = places[-1][1]
    if given is None:
        return ["/config.js: config.hosts.domain is set in a form not read"]
    if given.replace('"', "'") != f"'{domain}'":
        return [f"/config.js: config.hosts.domain is {given}, the entry gives {domain}"]
    return []


def stun_request(transaction: bytes) -> bytes:
    """A Binding request with no attribute, the magic cookie and
    ``transaction`` (12 bytes)."""
    return struct.pack("!HHI", BINDING_REQUEST, 0, STUN_COOKIE) + transaction


def stun_outcome(transaction: bytes, answer: bytes) -> str:
    """``success``, or what is wrong with ``answer`` to the request of
    ``transaction``: a Binding success response of it, with the message's own
    length and an XOR-MAPPED-ADDRESS -- the address coturn saw."""
    if len(answer) < 20:
        return "not a STUN message"
    kind, length, cookie = struct.unpack("!HHI", answer[:8])
    if cookie != STUN_COOKIE:
        return "no magic cookie"
    if answer[8:20] != transaction:
        return "another transaction id"
    if kind == BINDING_ERROR:
        return "a Binding error response"
    if kind != BINDING_SUCCESS:
        return f"not a Binding answer ({kind:#06x})"
    if length != len(answer) - 20:
        return "a length that is not the message's"
    attributes = answer[20:]
    offset = 0
    while offset + 4 <= len(attributes):
        kind, size = struct.unpack("!HH", attributes[offset : offset + 4])
        if kind == XOR_MAPPED_ADDRESS:
            return "success"
        offset += 4 + (size + 3) // 4 * 4
    return "no XOR-MAPPED-ADDRESS"


def stun_binding(
    port: int, attempts: int = STUN_ATTEMPTS, timeout_s: float = STUN_TIMEOUT_S
) -> str:
    """STUN Binding to ``STUN_ADDRESS:port`` over UDP: ``success`` or why
    not."""
    transaction = secrets.token_bytes(12)
    request = stun_request(transaction)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout_s)
        for _ in range(attempts):
            sock.sendto(request, (STUN_ADDRESS, port))
            try:
                answer, _ = sock.recvfrom(2048)
            except TimeoutError:
                continue
            except ConnectionRefusedError:
                return "refused"
            return stun_outcome(transaction, answer)
    return f"no answer in {attempts} tries of {timeout_s:g} s"


class Xmpp:
    """A client of prosody over BOSH through web, stdlib only, connected by
    what an entry gives (DM-297), as lib-jitsi-meet connects: the path and
    query of ``service_url`` (its ``?room=``, which ``mod_end_conference``
    needs) with ``&token=`` added (``xmpp.ts:212-215``), the XMPP domain and
    the domain of the rooms of the answer, jicofo at ``focus.<domain>``
    (``moderator.js:104-108``); SASL ``ANONYMOUS``, a resource bound. The
    host of the address is the runner's port of web: TLS ends at the edge."""

    def __init__(self, given: dict[str, object]) -> None:
        address = signalling_path(str(given["service_url"]))
        self.address = with_token(address, str(given["token"]))
        self.domain = str(given["xmpp_domain"])
        self.muc = str(given["muc_domain"])
        self.focus = f"focus.{self.domain}"
        self.end = f"endconference.{self.domain}"
        self.rid = secrets.randbelow(10**9) + 10**6
        self.sid = ""
        self.inbox: list[ET.Element] = []
        self.answered: set[str] = set()

    def _post(self, attrs: str, payload: str = "") -> list[ET.Element]:
        self.rid += 1
        sid = f" sid='{self.sid}'" if self.sid else ""
        status, answer = request(
            WEB,
            "POST",
            self.address,
            f"<body rid='{self.rid}'{sid} xmlns='{BOSH}' {attrs}>{payload}</body>",
        )
        if status != 200:
            raise SystemExit(f"BOSH: HTTP {status}")
        body = ET.fromstring(answer)  # noqa: S314 -- our own stack
        if body.get("type") == "terminate":
            raise SystemExit(f"BOSH: terminated, {body.get('condition')}")
        if not self.sid:
            self.sid = body.get("sid") or ""
        return list(body)

    def send(self, stanza: str = "") -> None:
        self.inbox += self._post("", stanza)

    def open(self) -> None:
        self.inbox += self._post(
            f"to='{self.domain}' xml:lang='en' wait='10' hold='1'"
            " ver='1.6' xmpp:version='1.0' xmlns:xmpp='urn:xmpp:xbosh'"
        )
        self.send(f"<auth xmlns='{SASL}' mechanism='ANONYMOUS'/>")
        self.wait(lambda e: e.tag in (f"{{{SASL}}}success", f"{{{SASL}}}failure"))
        if not any(e.tag == f"{{{SASL}}}success" for e in self.inbox):
            raise SystemExit("XMPP: the token of app was not taken")
        self.inbox.clear()
        self.inbox += self._post(
            f"to='{self.domain}' xml:lang='en' xmpp:restart='true'"
            " xmlns:xmpp='urn:xmpp:xbosh'"
        )
        self.send(
            f"<iq xmlns='{XMPP_CLIENT}' type='set' id='bind'>"
            "<bind xmlns='urn:ietf:params:xml:ns:xmpp-bind'/></iq>"
        )
        self.wait(lambda e: e.tag == f"{{{XMPP_CLIENT}}}iq" and e.get("id") == "bind")

    def wait(self, wanted: Callable[[ET.Element], bool]) -> ET.Element:
        deadline = time.monotonic() + XMPP_WAIT_S
        while time.monotonic() < deadline:
            for element in self.inbox:
                if wanted(element):
                    return element
            self.send()
        raise SystemExit("XMPP: no answer in time")

    def conference(self, room: str, iq_id: str) -> ET.Element:
        """The conference IQ to jicofo -- what mod_reservations asks app on."""
        self.send(
            f"<iq xmlns='{XMPP_CLIENT}' type='set' to='{self.focus}' id='{iq_id}'>"
            f"<conference xmlns='http://jitsi.org/protocol/focus'"
            f" room='{room}@{self.muc}' machine-uid='ci'/></iq>"
        )
        return self.wait(
            lambda e: e.tag == f"{{{XMPP_CLIENT}}}iq" and e.get("id") == iq_id
        )

    def join(self, room: str, nick: str) -> tuple[str, str]:
        """In the room; (affiliation, role) the room gave. A presence of type
        error from the same address is a refusal, never an entry."""
        self.send(
            f"<presence xmlns='{XMPP_CLIENT}' to='{room}@{self.muc}/{nick}'>"
            "<x xmlns='http://jabber.org/protocol/muc'/></presence>"
        )
        answer = self.wait(
            lambda e: (
                e.tag == f"{{{XMPP_CLIENT}}}presence"
                and (e.get("from") or "").endswith(f"/{nick}")
            )
        )
        return entry_roles(nick, answer)

    def leave(self, room: str, nick: str) -> None:
        self.send(
            f"<presence xmlns='{XMPP_CLIENT}' type='unavailable'"
            f" to='{room}@{self.muc}/{nick}'/>"
        )

    def answer_sets(self) -> None:
        """A result to every IQ set the client got (jicofo's Jingle among
        them): a client that does not answer is dropped."""
        for element in self.inbox:
            if (
                element.tag == f"{{{XMPP_CLIENT}}}iq"
                and element.get("type") == "set"
                and element.get("id") not in self.answered
            ):
                self.answered.add(element.get("id") or "")
                self.send(
                    f"<iq xmlns='{XMPP_CLIENT}' type='result'"
                    f" id='{element.get('id')}' to='{element.get('from')}'/>"
                )

    def watch(self, nick: str) -> tuple[bool, list[tuple[str, str, str]]]:
        """The roles the room gives ``nick``, until jicofo invites it -- and
        2 s more -- or WATCH_S without that; whether the invite came."""
        started = time.monotonic()
        invited_at: float | None = None
        while True:
            self.send()
            self.answer_sets()
            if invited_at is None and any(is_session_initiate(e) for e in self.inbox):
                invited_at = time.monotonic()
            now = time.monotonic()
            if invited_at is not None and now >= invited_at + 2:
                break
            if now >= started + WATCH_S:
                break
        roles = [
            own_presence(e)
            for e in self.inbox
            if e.tag == f"{{{XMPP_CLIENT}}}presence"
            and (e.get("from") or "").endswith(f"/{nick}")
        ]
        return invited_at is not None, roles

    def end_conference(self) -> None:
        self.send(
            f"<message xmlns='{XMPP_CLIENT}' to='{self.end}'>"
            "<end_conference/></message>"
        )


def _api(key: str, method: str, path: str, body: object = None) -> dict[str, object]:
    connection = http.client.HTTPConnection(*APP, timeout=30)
    try:
        headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}
        payload = None if body is None else json.dumps(body)
        connection.request(method, path, body=payload, headers=headers)
        response = connection.getresponse()
        answer: dict[str, object] = json.loads(response.read() or b"{}")
        if response.status >= 300:
            raise SystemExit(f"API {method} {path}: HTTP {response.status} {answer}")
        return answer
    finally:
        connection.close()


def _feed_until(
    key: str, wanted: Callable[[dict[str, object]], bool], what: str
) -> dict[str, object]:
    deadline = time.monotonic() + XMPP_WAIT_S
    while time.monotonic() < deadline:
        events = _api(key, "GET", "/v1/events?limit=500")["events"]
        if not isinstance(events, list):
            raise SystemExit("the feed: no list of events")
        for event in events:
            if wanted(event):
                return event  # type: ignore[no-any-return]
        time.sleep(0.5)
    raise SystemExit(f"the feed: {what} did not come in time")


def chain(folder: Path, client: str) -> list[str]:
    """A meeting made by API, its host in by the token over BOSH: the
    conference IQ makes prosody ask app (the reservation), joining writes
    ``entered``, leaving ``left``; in again and ``<end_conference/>`` --
    ``closed`` by ``host``. Every fact read back from ``/v1/events``.

    Every client connects by what its entry gives (DM-297): the fields are
    in form for the stack's host, the XMPP domain is ``hosts.domain`` of
    ``/config.js`` (``client``), coturn answers STUN Binding on the port
    given; ``?room=`` of the address is what makes the host's
    ``<end_conference/>`` close the meeting."""
    key = (folder / "consumer_keys").read_text("utf-8").split(":", 1)[1].strip()
    public = _env(folder)["MEET_PUBLIC_HOST"]
    problems: list[str] = []
    closes = (datetime.now(UTC) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    meeting = _api(
        key, "POST", "/v1/meetings", {"closes_at": closes, "max_participants": 2}
    )
    meeting_id = str(meeting["id"])
    host = "ci-host"

    def entry(role: str) -> tuple[dict[str, object], str]:
        given = _api(
            key,
            "POST",
            f"/v1/meetings/{meeting_id}/entries",
            {
                "participant_id": host if role == "host" else "ci-participant",
                "role": role,
                "display_name": "ci",
            },
        )
        found = connection_problems(given, public)
        problems.extend(f"the entry of a {role}: {problem}" for problem in found)
        return given, str(given["room"])

    def movement(kind: str) -> Callable[[dict[str, object]], bool]:
        return lambda e: (
            e.get("meeting_id") == meeting_id
            and e.get("kind") == kind
            and e.get("participant_id") == host
        )

    def conference(xmpp: Xmpp, room: str, iq_id: str) -> None:
        answer = xmpp.conference(room, iq_id)
        if answer.get("type") != "result":
            kind = answer.get("type")
            raise SystemExit(f"prosody: the conference IQ {iq_id} was answered {kind}")

    given, room = entry("host")
    problems += client_domain_problems(client, str(given["xmpp_domain"]))
    port = stun_port(given, public)
    if port is not None:
        outcome = stun_binding(port)
        line = f"coturn, STUN Binding on {port}/udp: {outcome}"
        print(line)
        if outcome != "success":
            problems.append(line)
    first = Xmpp(given)
    first.open()
    conference(first, room, "c1")
    first.join(room, "ci1")
    entered = _feed_until(key, movement("entered"), "entered of the host")
    first.leave(room, "ci1")
    left = _feed_until(key, movement("left"), "left of the host")
    print(f"prosody -> app: entered {entered['event_id']}, left {left['event_id']}")

    # The participant first and alone: nobody may make it an owner, not as
    # "the first in", not as one who logged in to jicofo (FIX 2).
    given, room = entry("participant")
    third = Xmpp(given)
    third.open()
    conference(third, room, "c2")
    roles = third.join(room, "ci2")
    if roles[1] != "participant":
        problems.append(f"a participant first in is {roles}, no participant")

    given, room = entry("host")
    second = Xmpp(given)
    second.open()
    conference(second, room, "c3")
    roles = second.join(room, "ci3")
    if roles != ("owner", "moderator"):
        problems.append(f"the host in by the token is {roles}, not owner, moderator")

    invited, seen = third.watch("ci2")
    how = "to jicofo's invite" if invited else f"{WATCH_S:.0f} s, no invite"
    print(f"prosody: the participant watched {how}, {len(seen)} presences")
    problems += participant_problems(seen)
    third.end_conference()
    time.sleep(5)
    if _api(key, "GET", f"/v1/meetings/{meeting_id}").get("closed_at") is not None:
        problems.append("<end_conference/> of a participant closed the meeting")
    else:
        print("prosody: <end_conference/> of a participant closed nothing")

    second.end_conference()
    closed = _feed_until(
        key,
        lambda e: e.get("meeting_id") == meeting_id and e.get("kind") == "closed",
        "closed after <end_conference/> of the host",
    )
    read = _api(key, "GET", f"/v1/meetings/{meeting_id}")
    if closed.get("closed_by") != "host" or read.get("closed_by") != "host":
        problems.append(f"the end by the host closed by {closed.get('closed_by')}")
    else:
        print("prosody -> app: <end_conference/> of the host closed it by host")
    return problems


# -- selftest --------------------------------------------------------------


def selftest() -> int:
    """The reading of answers must tell success, failure and neither apart,
    and the module check must refuse a changed, a missing and no module."""
    wrong: list[str] = []
    bodies = {
        "success": f"<body xmlns='{BOSH}'><success xmlns='{SASL}'/></body>",
        "failure": f"<body xmlns='{BOSH}'><failure xmlns='{SASL}'><not-authorized/>"
        "</failure></body>",
        "none": f"<body xmlns='{BOSH}'/>",
    }
    for expected, body in bodies.items():
        if sasl_outcome(body) != expected:
            wrong.append(f"a body of {expected}")
    try:
        sasl_outcome("<html/>")
        wrong.append("a page that is no BOSH body")
    except ValueError:
        pass
    good = "".join(f"{d}  {PLUGINS}/{n}\n" for n, d in MODULES.items())
    if module_problems(good):
        wrong.append("the pinned modules")
    first = next(iter(MODULES))
    changed = good.replace(MODULES[first], hashlib.sha256(b"x").hexdigest(), 1)
    dropped = "".join(good.splitlines(keepends=True)[1:])
    for name, listing in {
        "a changed module": changed,
        "a missing module": dropped,
        "no module": "",
    }.items():
        if not module_problems(listing):
            wrong.append(name)
    client = (
        "// Prejoin page.\nconfig.prejoinConfig = {\n    enabled: true,\n\n"
        "    // Hides the participant name editing field.\n"
        "    hideDisplayName: false\n};\n"
        "// Welcome page.\nconfig.welcomePage = {\n    disabled: true\n};\n"
        "config.enableClosePage = false;\n"
        "// Default language.\nconfig.defaultLanguage = 'ru';\n"
        "// Deep Linking\nconfig.disableDeepLinking = true;\n"
    )
    if client_problems(client):
        wrong.append("the client as meet needs it")
    refused = {
        "deep linking on": client.replace(
            "disableDeepLinking = true", "disableDeepLinking = false"
        ),
        "no language": client.replace("config.defaultLanguage = 'ru';\n", ""),
        "another language": client.replace("'ru'", "'en'"),
        "the welcome page on": client.replace("disabled: true", "disabled: false"),
        "the prejoin page off": client.replace("enabled: true", "enabled: false"),
        "a later assignment undoing one": client
        + "config.disableDeepLinking = false;\n",
        "an object without the key": client + "config.welcomePage = {\n};\n",
        "a value in a form not read": client.replace(
            "disableDeepLinking = true", "disableDeepLinking = True"
        ),
        "only a comment setting it": client.replace(
            "config.defaultLanguage = 'ru';", "// config.defaultLanguage = 'ru';"
        ),
        "nothing served": "",
    }
    for name, text in refused.items():
        if not client_problems(text):
            wrong.append(f"the client with {name}")
    taken = {
        "a later assignment setting it right": refused["deep linking on"]
        + "config.disableDeepLinking = true;\n",
        "a field set alone after its object": refused["the prejoin page off"]
        + "config.prejoinConfig.enabled = true;\n",
        "a language in double quotes": client.replace("'ru'", '"ru"'),
    }
    for name, text in taken.items():
        if client_problems(text):
            wrong.append(f"the client with {name}")
    muc = f"xmlns='{XMPP_CLIENT}' from='r@{XMPP_MUC_DOMAIN}/n'"
    item = f"<x xmlns='{MUC_USER}'><item affiliation='{{}}' role='{{}}'/></x>"
    presences = {
        ("available", "owner", "moderator"): f"<presence {muc}>"
        + item.format("owner", "moderator")
        + "</presence>",
        ("available", "none", "participant"): f"<presence {muc}>"
        + item.format("none", "participant")
        + "</presence>",
        (
            "error",
            "",
            "",
        ): f"<presence {muc} type='error'><error type='auth'/></presence>",
    }
    for roles, raw in presences.items():
        if own_presence(ET.fromstring(raw)) != roles:  # noqa: S314 -- our own text
            wrong.append(f"a presence of {roles}")
    both = (
        "muc.meet.jitsi:meet                 info\tloaded\n"
        "muc.meet.jitsi:token_affiliation    info\tloaded\n"
    )
    try:
        entry_roles("n", ET.fromstring(presences[("error", "", "")]))  # noqa: S314
        wrong.append("a refused entry taken as an entry")
    except SystemExit:
        pass
    if loaded_problems(both):
        wrong.append("the modules loaded")
    for name, log in {
        "no module loaded": "",
        "token_affiliation not loaded": both.splitlines()[0],
        "token_affiliation at debug": both.replace(
            "affiliation    info", "affiliation    debug"
        ),
        "meet at debug": both.replace("meet                 info", "meet  debug"),
    }.items():
        if not loaded_problems(log):
            wrong.append(f"a log with {name}")
    off = f"Jicofo 2026-12-14 INFO: [1] JicofoServices.<init>#209: {JICOFO_LOGIN_OFF}\n"
    on = (
        f"Jicofo 2026-12-14 INFO: [1] JicofoServices.<init>#193: {JICOFO_LOGIN_ON} with"
    )
    if jicofo_login_problems(off):
        wrong.append("jicofo with its login off")
    for name, log in {
        "its login on": on,
        "both lines": off + on,
        "no line": "",
    }.items():
        if not jicofo_login_problems(log):
            wrong.append(f"jicofo with {name}")
    invite = (
        f"<iq xmlns='{XMPP_CLIENT}' type='set' id='j1'>"
        f"<jingle xmlns='{JINGLE}' action='session-initiate'/></iq>"
    )
    not_invites = [
        invite.replace("session-initiate", "session-terminate"),
        invite.replace("type='set'", "type='result'"),
        f"<iq xmlns='{XMPP_CLIENT}' type='set' id='j2'/>",
    ]
    if not is_session_initiate(ET.fromstring(invite)):  # noqa: S314 -- our text
        wrong.append("jicofo's invite")
    for raw in not_invites:
        if is_session_initiate(ET.fromstring(raw)):  # noqa: S314 -- our text
            wrong.append(f"no invite taken for one: {raw[:60]}")
    plain = [("available", "none", "participant")] * 2
    if participant_problems(plain):
        wrong.append("a participant who stays one")
    for name, given in {
        "made a moderator later": [*plain, ("available", "none", "moderator")],
        "made an owner": [*plain, ("available", "owner", "participant")],
        "made an admin": [*plain, ("available", "admin", "participant")],
        "never seen": [],
    }.items():
        if not participant_problems(given):
            wrong.append(f"a participant {name}")
    commit = "0" * 40
    built = build_command(Path("stack"), commit)
    for name, value in (("PRIMER_RELEASE", CI_RELEASE), ("PRIMER_COMMIT", commit)):
        argument = f"{name}={value}"
        if argument not in built or built[built.index(argument) - 1] != "--build-arg":
            wrong.append(f"the build of app without {name}")
    if built[-1] != "app" or "build" not in built:
        wrong.append("the build of something else than app")
    wrong += _connection_selftest()
    wrong += _stun_selftest()
    for name in wrong:
        print(f"selftest: {name} came out wrong", file=sys.stderr)
    if not wrong:
        print(
            "selftest: answers, modules, the build of app, the client, the fields"
            " of an entry and STUN read right"
        )
    return 1 if wrong else 0


def _connection_selftest() -> list[str]:
    """The fields of an entry, the address a client asks web at, the
    ``hosts.domain`` of ``/config.js``."""
    wrong: list[str] = []
    host, room = "Meet.CI.test", "0b4f7c1e-6d2a-4c3b-9e8f-1a2b3c4d5e6f"
    good: dict[str, object] = {
        "token": "a.b-c_d",
        "room": room,
        "service_url": f"https://meet.ci.test/http-bind?room={room}",
        "xmpp_domain": "meet.jitsi",
        "muc_domain": "muc.meet.jitsi",
        "stun_urls": ["stun:meet.ci.test:3478"],
    }
    if connection_problems(good, host) or stun_port(good, host) != 3478:
        wrong.append("an entry as it should be")
    url = str(good["service_url"])
    refused: dict[str, dict[str, object]] = {
        "an address without ?room=": {"service_url": url.split("?")[0]},
        "an address of another room": {"service_url": url.replace("0b4f", "1b4f")},
        "an address with more in its query": {"service_url": url + "&x=1"},
        "an address over http": {"service_url": url.replace("https", "http")},
        "an address of another host": {"service_url": url.replace("ci.test", "x")},
        "an address with the host in upper case": {
            "service_url": url.replace("meet.ci", "Meet.CI")
        },
        "an address of another path": {"service_url": url.replace("bind", "bound")},
        "no address": {"service_url": None},
        "a room in upper case": {
            "room": room.upper(),
            "service_url": url.replace(room, room.upper()),
        },
        "no XMPP domain": {"xmpp_domain": ""},
        "no domain of rooms": {"muc_domain": None},
        "two STUN": {"stun_urls": ["stun:meet.ci.test:3478"] * 2},
        "no STUN": {"stun_urls": []},
        "a STUN as a string": {"stun_urls": "stun:meet.ci.test:3478"},
        "a STUN of another host": {"stun_urls": ["stun:meet.other:3478"]},
        "a STUN in upper case": {"stun_urls": ["stun:Meet.CI.test:3478"]},
        "a STUN without a port": {"stun_urls": ["stun:meet.ci.test"]},
        "a STUN on port 0": {"stun_urls": ["stun:meet.ci.test:0"]},
        "a TURN for a STUN": {"stun_urls": ["turn:meet.ci.test:3478"]},
    }
    for name, change in refused.items():
        if not connection_problems({**good, **change}, host):
            wrong.append(f"an entry with {name}")
    address = with_token(signalling_path(url), "a.b-c_d")
    if address != f"/http-bind?room={room}&token=a.b-c_d":
        wrong.append(f"the address asked: {address}")
    if with_token(signalling_path(url.split("?")[0]), "t") != "/http-bind?token=t":
        wrong.append("the address asked without a query")
    client = (
        "var config = {};\n\nconfig.hosts = {};\n"
        "config.hosts.domain = 'meet.jitsi';\n\n"
        'var subdomain = \'<!--# echo var="subdomain" default="" -->\';\n'
        "config.hosts.muc = 'muc.' + subdomain + 'meet.jitsi';\n"
    )
    if client_domain_problems(client, "meet.jitsi"):
        wrong.append("the domain of /config.js as the entry gives it")
    for name, (text, domain) in {
        "another domain given": (client, "meet.other"),
        "another domain served": (
            client.replace("'meet.jitsi';", "'x';"),
            "meet.jitsi",
        ),
        "no domain served": (
            client.replace("config.hosts.domain", "// x"),
            "meet.jitsi",
        ),
        "a domain in a form not read": (
            client.replace("'meet.jitsi';", "'meet.' + 'jitsi';"),
            "meet.jitsi",
        ),
        "nothing served": ("", "meet.jitsi"),
    }.items():
        if not client_domain_problems(text, domain):
            wrong.append(f"the domain of /config.js with {name}")
    return wrong


def _binding_answer(transaction: bytes, kind: int, *attributes: bytes) -> bytes:
    body = b"".join(attributes)
    return struct.pack("!HHI", kind, len(body), STUN_COOKIE) + transaction + body


def _stun_selftest() -> list[str]:
    """The reading of a STUN answer, and a Binding over a real UDP socket to
    a responder here: one that loses the first request, one that never
    answers."""
    wrong: list[str] = []
    tid = bytes(range(12))
    mapped = struct.pack("!HHBBHI", XOR_MAPPED_ADDRESS, 8, 0, 1, 0x1234, 0x01020304)
    software = struct.pack("!HH", 0x8022, 5) + b"cotur" + b"\0\0\0"
    request = stun_request(tid)
    if len(request) != 20 or request[:2] != b"\x00\x01" or request[8:] != tid:
        wrong.append("the Binding request")
    good = _binding_answer(tid, BINDING_SUCCESS, software, mapped)
    if stun_outcome(tid, good) != "success":
        wrong.append("a Binding success response")
    refused = {
        "a Binding error response": _binding_answer(tid, BINDING_ERROR, mapped),
        "another transaction id": _binding_answer(bytes(12), BINDING_SUCCESS, mapped),
        "no magic cookie": good[:4] + b"\0\0\0\0" + good[8:],
        "no XOR-MAPPED-ADDRESS": _binding_answer(tid, BINDING_SUCCESS, software),
        "a request for an answer": _binding_answer(tid, BINDING_REQUEST, mapped),
        "a length that is not the message's": good[:-4],
        "a short message": good[:19],
        "nothing": b"",
    }
    for name, answer in refused.items():
        if stun_outcome(tid, answer) == "success":
            wrong.append(f"a STUN answer with {name}")

    def responder(sock: socket.socket, lose: int, done: threading.Event) -> None:
        seen = 0
        while not done.is_set():
            try:
                data, peer = sock.recvfrom(2048)
            except TimeoutError:
                continue
            seen += 1
            if seen > lose:
                sock.sendto(_binding_answer(data[8:20], BINDING_SUCCESS, mapped), peer)

    for lose, expected in ((1, "success"), (10**6, "no answer")):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.bind((STUN_ADDRESS, 0))
            sock.settimeout(0.05)
            done = threading.Event()
            thread = threading.Thread(target=responder, args=(sock, lose, done))
            thread.start()
            outcome = stun_binding(sock.getsockname()[1], attempts=3, timeout_s=0.3)
            done.set()
            thread.join()
        if not outcome.startswith(expected):
            wrong.append(f"a Binding to a responder losing {lose}: {outcome}")
    return wrong


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="python ci/check_stack.py")
    parser.add_argument("--selftest", action="store_true")
    parser.add_argument(
        "action",
        nargs="?",
        choices=["prepare", "up", "check", "restart", "logs", "down"],
    )
    parser.add_argument("folder", nargs="?", type=Path)
    args = parser.parse_args(argv)
    if args.selftest:
        return selftest()
    if args.action is None or args.folder is None:
        parser.error("an action and a folder")
    actions = {
        "prepare": prepare,
        "up": up,
        "check": check,
        "restart": restart,
        "logs": logs,
        "down": down,
    }
    return actions[args.action](args.folder)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
