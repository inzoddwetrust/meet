"""The places of one configuration agree: ``primer.yaml``, compose, ``Settings``.

    python ci/check_config.py              check, print every problem
    python ci/check_config.py --selftest   planted defects must be refused

A key of the configuration lives in several places at once (par0 14): ``env``
of ``primer.yaml``, the compose file, the settings of the app. ``pridem check``
reads ``primer.yaml`` and compose each by the machine's rules, but not every
place against the others. This check does, five ways:

a) every key of ``env`` is a variable of the compose file of a stack (``${KEY``)
   or a secret file (``asked`` with ``file``: no variable, read by its path);
b) every required field of ``Settings`` (no default) comes in the environment
   of the ``app`` service in compose, or is one the machine sets itself
   (``MACHINE_SETS``, each with its source);
c) every secret file of ``env`` is read by the code at its ``file.path``: the
   constant ``SECRET_FILES`` names for it holds that same path, and no
   constant there stands for a key ``env`` does not declare as a file;
d) prosody takes the entry tokens app signs (DM-176, DM-178): in the
   environment of the compose service ``prosody``, ``JWT_APP_ID`` and
   ``JWT_ACCEPTED_ISSUERS`` are ``JWT_APP_ID`` of ``app/entry_token.py``,
   ``JWT_ACCEPTED_AUDIENCES`` its ``JWT_AUDIENCE``, ``XMPP_DOMAIN`` its
   ``JWT_XMPP_DOMAIN``, and ``JWT_APP_SECRET`` the variable app signs with;
e) the stack is what an entry tells a client to connect to (DM-297): the
   ``XMPP_DOMAIN`` of prosody, jicofo, jvb and web is ``JWT_XMPP_DOMAIN`` of
   ``app/entry_token.py``, the ``XMPP_MUC_DOMAIN`` of prosody, jicofo and web
   its ``XMPP_MUC_DOMAIN``; its ``STUN_PORT`` is the ``--listening-port`` of
   the service ``turn``, published as it is over UDP (``<p>:<p>/udp``), and
   the ``TURN_PORT`` prosody gives clients.

The names of ``primer.yaml`` against compose (``app.service``,
``test.services``) and the ports of ``host.ports`` against what compose
publishes, both ways, the machine checks itself since ``v0.1.13`` (DM-220,
DM-209); this check left them with the move to ``v0.1.25`` (DM-179).

Nothing checked is a problem too: a check that finds no key, no service or no
required field to check proves nothing.
"""

import argparse
import importlib.util
import re
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
PRIMER_YAML = "primer.yaml"
SETTINGS_FILE = "backend/app/config.py"

# The constants of the entry token (DM-176) and the variables of prosody that
# must hold them (DM-178): variable of prosody -> constant of ENTRY_MODULE.
ENTRY_MODULE = "backend/app/entry_token.py"
PROSODY_SERVICE = "prosody"
PROSODY_TOKEN = {
    "JWT_APP_ID": "JWT_APP_ID",
    "JWT_ACCEPTED_ISSUERS": "JWT_APP_ID",
    "JWT_ACCEPTED_AUDIENCES": "JWT_AUDIENCE",
    "XMPP_DOMAIN": "JWT_XMPP_DOMAIN",
}
# The secret both sides use: prosody's JWT_APP_SECRET is the variable app
# reads as MEET_JWT_SECRET.
TOKEN_SECRET = ("JWT_APP_SECRET", "${MEET_JWT_SECRET:?}")

# What an entry tells a client to connect to (DM-297), against the stack:
# service -> its variable -> the constant of ENTRY_MODULE it must hold. Every
# service of Jitsi that names a domain names the same ones.
STACK_DOMAINS = {
    "prosody": {"XMPP_DOMAIN": "JWT_XMPP_DOMAIN", "XMPP_MUC_DOMAIN": "XMPP_MUC_DOMAIN"},
    "jicofo": {"XMPP_DOMAIN": "JWT_XMPP_DOMAIN", "XMPP_MUC_DOMAIN": "XMPP_MUC_DOMAIN"},
    "jvb": {"XMPP_DOMAIN": "JWT_XMPP_DOMAIN"},
    "web": {"XMPP_DOMAIN": "JWT_XMPP_DOMAIN", "XMPP_MUC_DOMAIN": "XMPP_MUC_DOMAIN"},
}
# The STUN of the stack is coturn's: the port it listens on, published as it
# is over UDP, and the port prosody gives clients for TURN.
TURN_SERVICE = "turn"
STUN_CONSTANT = "STUN_PORT"
LISTENING_PORT = "--listening-port="
PROSODY_TURN_PORT = "TURN_PORT"

# A secret file of env -> the module that reads it and the constant of its
# path there (par0 14: the app reads a secret file by the path of primer.yaml).
SECRET_FILES = {
    "MEET_CONSUMER_KEYS": ("backend/app/consumers.py", "CONSUMER_KEYS_FILE"),
}

# Variables of the app the machine sets itself, not compose: the build
# arguments of every build, which the Dockerfile turns into the image's
# environment. Source: contract 3 rule 19; pridem/steps/build.py,
# build_args (primer v0.1.10, bb29c6c).
MACHINE_SETS = {
    "PRIMER_RELEASE": "contract 3 rule 19 (pridem/steps/build.py build_args)",
    "PRIMER_COMMIT": "contract 3 rule 19 (pridem/steps/build.py build_args)",
}

VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)")


def _mapping(value: object, where: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(k, str) for k in value):
        raise ValueError(f"{where} is not a mapping")
    return {str(k): v for k, v in value.items()}


def _load(path: Path) -> dict[str, object]:
    loaded: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    return _mapping(loaded, str(path.name))


def _strings(value: object) -> Iterator[str]:
    """Every string of a parsed YAML document, keys and values."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _environment(service: dict[str, object]) -> set[str]:
    """The names of a compose service's ``environment``, map or list form."""
    env = service.get("environment")
    if isinstance(env, dict):
        return {str(name) for name in env}
    if isinstance(env, list):
        return {str(item).split("=", 1)[0] for item in env}
    return set()


def _module_constant(root: Path, module_file: str, name: str) -> object:
    file = root / module_file
    spec = importlib.util.spec_from_file_location("_checked_module", file)
    if spec is None or spec.loader is None:
        raise ValueError(f"{module_file} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if not hasattr(module, name):
        raise ValueError(f"{module_file} has no {name}")
    value: object = getattr(module, name)
    return value


def secret_file_problems(root: Path, env: dict[str, object]) -> list[str]:
    """(c): every secret file of ``env`` is read at its path, and only they."""
    problems: list[str] = []
    files = {
        key: _mapping(_mapping(raw, f"env.{key}")["file"], f"env.{key}.file")
        for key, raw in env.items()
        if "file" in _mapping(raw, f"env.{key}")
    }
    for key, declared in files.items():
        if key not in SECRET_FILES:
            problems.append(f"env.{key} is a secret file no code is known to read")
            continue
        module_file, constant = SECRET_FILES[key]
        path = str(_module_constant(root, module_file, constant))
        if path != declared.get("path"):
            problems.append(
                f"env.{key}: primer.yaml mounts it at {declared.get('path')!r},"
                f" {module_file} {constant} reads {path!r}"
            )
    for key in SECRET_FILES.keys() - files.keys():
        problems.append(f"{key}: the code reads a secret file env does not declare")
    return problems


def _environment_values(service: dict[str, object]) -> dict[str, str]:
    env = service.get("environment")
    if isinstance(env, dict):
        return {str(k): str(v) for k, v in env.items()}
    if isinstance(env, list):
        return dict(str(item).partition("=")[::2] for item in env)
    return {}


def token_problems(root: Path, prosody: dict[str, object]) -> list[str]:
    """(d): prosody's variables hold the constants of the entry token."""
    problems: list[str] = []
    values = _environment_values(prosody)
    for variable, constant in PROSODY_TOKEN.items():
        expected = str(_module_constant(root, ENTRY_MODULE, constant))
        if values.get(variable) != expected:
            problems.append(
                f"prosody {variable} is {values.get(variable)!r},"
                f" {ENTRY_MODULE} {constant} is {expected!r}"
            )
    variable, expected = TOKEN_SECRET
    if values.get(variable) != expected:
        problems.append(
            f"prosody {variable} is {values.get(variable)!r}, not {expected!r}"
        )
    return problems


def connection_problems(root: Path, services: dict[str, object]) -> list[str]:
    """(e): the domains of every service of Jitsi and the port of coturn are
    the constants an entry gives a client."""
    problems: list[str] = []
    for name, variables in STACK_DOMAINS.items():
        if name not in services:
            problems.append(f"no compose service {name}: its domains are unchecked")
            continue
        values = _environment_values(_mapping(services[name], name))
        for variable, constant in variables.items():
            expected = str(_module_constant(root, ENTRY_MODULE, constant))
            if values.get(variable) != expected:
                problems.append(
                    f"{name} {variable} is {values.get(variable)!r},"
                    f" {ENTRY_MODULE} {constant} is {expected!r}"
                )
    port = str(_module_constant(root, ENTRY_MODULE, STUN_CONSTANT))
    if TURN_SERVICE not in services:
        return [*problems, f"no compose service {TURN_SERVICE}: STUN is unchecked"]
    turn = _mapping(services[TURN_SERVICE], TURN_SERVICE)
    command = turn.get("command")
    arguments = [str(a) for a in command] if isinstance(command, list) else []
    listening = [
        a.removeprefix(LISTENING_PORT)
        for a in arguments
        if a.startswith(LISTENING_PORT)
    ]
    if listening != [port]:
        problems.append(
            f"{TURN_SERVICE} listens on {listening or 'no --listening-port'},"
            f" {ENTRY_MODULE} {STUN_CONSTANT} is {port}"
        )
    published = turn.get("ports")
    ports = [str(p) for p in published] if isinstance(published, list) else []
    if f"{port}:{port}/udp" not in ports:
        problems.append(
            f"{TURN_SERVICE} does not publish {port}:{port}/udp,"
            f" {ENTRY_MODULE} {STUN_CONSTANT} is {port}"
        )
    prosody = _environment_values(_mapping(services.get(PROSODY_SERVICE, {}), "p"))
    if prosody.get(PROSODY_TURN_PORT) != port:
        problems.append(
            f"{PROSODY_SERVICE} {PROSODY_TURN_PORT} is"
            f" {prosody.get(PROSODY_TURN_PORT)!r},"
            f" {ENTRY_MODULE} {STUN_CONSTANT} is {port}"
        )
    return problems


def required_settings(root: Path) -> list[str]:
    """The variable of every required field of ``Settings`` in ``root``."""
    file = root / SETTINGS_FILE
    spec = importlib.util.spec_from_file_location("_checked_config", file)
    if spec is None or spec.loader is None:
        raise ValueError(f"{SETTINGS_FILE} cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    settings: object = module.Settings
    fields: object = getattr(settings, "model_fields", None)
    if not isinstance(fields, dict):
        raise ValueError(f"{SETTINGS_FILE}: Settings has no model_fields")
    names: list[str] = []
    for name, info in fields.items():
        if not info.is_required():
            continue
        alias: object = info.validation_alias
        if not isinstance(alias, str):
            raise ValueError(f"Settings.{name}: its variable is not one name")
        names.append(alias)
    return names


def collect(root: Path) -> list[str]:
    """Every problem of the configuration under ``root``."""
    problems: list[str] = []
    primer = _load(root / PRIMER_YAML)
    env = _mapping(primer.get("env", {}), "env")
    stacks = _mapping(primer.get("stacks", {}), "stacks")
    if not env:
        problems.append("primer.yaml: no key in env to check")
    if not stacks:
        problems.append("primer.yaml: no stack to check")

    used: set[str] = set()
    app_env: set[str] = set()
    prosody_seen = False
    for entry, raw in stacks.items():
        stack = _mapping(raw, f"stacks.{entry}")
        compose_file = str(stack.get("compose", ""))
        compose = _load(root / compose_file)
        services = _mapping(compose.get("services", {}), f"{compose_file} services")
        used |= {m.group(1) for s in _strings(compose) for m in VARIABLE.finditer(s)}

        app = _mapping(stack.get("app", {}), f"stacks.{entry}.app")
        app_service = app.get("service")
        if app_service in services:
            app_env |= _environment(_mapping(services[app_service], "app"))
        if PROSODY_SERVICE in services:
            prosody_seen = True
            problems += token_problems(
                root, _mapping(services[PROSODY_SERVICE], PROSODY_SERVICE)
            )
            problems += connection_problems(root, services)

    for key, raw in env.items():
        source = _mapping(raw, f"env.{key}")
        if "file" in source:
            continue
        if key not in used:
            problems.append(f"env.{key} is no variable of any compose file")
    problems += secret_file_problems(root, env)
    if not prosody_seen:
        problems.append("no compose service prosody: the entry token is unchecked")

    required = required_settings(root)
    if not required:
        problems.append(f"{SETTINGS_FILE}: no required field of Settings to check")
    for name in required:
        if name not in app_env and name not in MACHINE_SETS:
            problems.append(
                f"Settings needs {name}: not in the environment of the app"
                " service and not set by the machine"
            )
    return problems


def check(root: Path) -> int:
    """Print every problem; 1 if there is any."""
    problems = collect(root)
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print("primer.yaml, compose and Settings agree")
    return 1 if problems else 0


def _unused_key(root: Path) -> None:
    file = root / "docker-compose.yml"
    text = file.read_text(encoding="utf-8")
    file.write_text(text.replace("${POSTGRES_PASSWORD:?}", "fixed"), encoding="utf-8")


def _setting_without_variable(root: Path) -> None:
    file = root / SETTINGS_FILE
    text = file.read_text(encoding="utf-8")
    file.write_text(
        text
        + '\n    planted: str = Field(validation_alias="PLANTED_KEY", min_length=1)\n',
        encoding="utf-8",
    )


def _secret_file_unread(root: Path) -> None:
    file = root / PRIMER_YAML
    text = file.read_text(encoding="utf-8")
    file.write_text(
        text.replace(
            "env:\n",
            "env:\n  PLANTED_KEYS: { source: asked, file: { path: /run/secrets/k } }\n",
            1,
        ),
        encoding="utf-8",
    )


def _secret_file_other_path(root: Path) -> None:
    file = root / SECRET_FILES["MEET_CONSUMER_KEYS"][0]
    text = file.read_text(encoding="utf-8")
    file.write_text(
        text.replace('Path("/run/secrets/consumer_keys")', 'Path("/run/other")', 1),
        encoding="utf-8",
    )


def _secret_file_undeclared(root: Path) -> None:
    file = root / PRIMER_YAML
    text = file.read_text(encoding="utf-8")
    kept = [
        line
        for line in text.splitlines(keepends=True)
        if "MEET_CONSUMER_KEYS" not in line
    ]
    file.write_text("".join(kept), encoding="utf-8")


def _setting_from_compose(root: Path) -> None:
    _setting_without_variable(root)
    file = root / "docker-compose.yml"
    text = file.read_text(encoding="utf-8")
    file.write_text(
        text.replace(
            "    environment:\n",
            "    environment:\n      PLANTED_KEY: ${POSTGRES_PASSWORD:?}\n",
            1,
        ),
        encoding="utf-8",
    )


def _prosody_variable(variable: str, value: str) -> Callable[[Path], None]:
    def plant(root: Path) -> None:
        file = root / "docker-compose.yml"
        text = file.read_text(encoding="utf-8")
        pattern = re.compile(rf"^(      {variable}: ).*$", re.MULTILINE)
        file.write_text(pattern.sub(rf"\g<1>{value}", text, count=1), encoding="utf-8")

    return plant


def _in_service(service: str, old: str, new: str) -> Callable[[Path], None]:
    """Replace ``old`` by ``new`` once, inside the block of one compose
    service only: the same variable stands in several services."""

    def plant(root: Path) -> None:
        file = root / "docker-compose.yml"
        text = file.read_text(encoding="utf-8")
        block = re.search(rf"^  {service}:\n(?:(?:    .*|\s*)\n)*", text, re.MULTILINE)
        if block is None:
            return
        part = block.group(0).replace(old, new, 1)
        file.write_text(
            text[: block.start()] + part + text[block.end() :], encoding="utf-8"
        )

    return plant


def _entry_constant(old: str, new: str) -> Callable[[Path], None]:
    def plant(root: Path) -> None:
        file = root / ENTRY_MODULE
        text = file.read_text(encoding="utf-8")
        file.write_text(text.replace(old, new, 1), encoding="utf-8")

    return plant


def _token_constant(root: Path) -> None:
    file = root / ENTRY_MODULE
    text = file.read_text(encoding="utf-8")
    file.write_text(
        text.replace('JWT_AUDIENCE = "meet"', 'JWT_AUDIENCE = "jitsi"', 1),
        encoding="utf-8",
    )


# planted defect -> the change that plants it in a copy; each must be refused.
DEFECTS: dict[str, Callable[[Path], None]] = {
    "a key of env no compose file uses": _unused_key,
    "a required setting no one sets": _setting_without_variable,
    "a secret file no code reads": _secret_file_unread,
    "the code reads a secret file at another path": _secret_file_other_path,
    "the code reads a secret file env does not declare": _secret_file_undeclared,
    "prosody's app id differs": _prosody_variable("JWT_APP_ID", "jitsi"),
    "prosody's issuers differ": _prosody_variable("JWT_ACCEPTED_ISSUERS", "jitsi"),
    "prosody's audience differs": _prosody_variable("JWT_ACCEPTED_AUDIENCES", '"*"'),
    "prosody's XMPP domain differs": _prosody_variable("XMPP_DOMAIN", "meet.test"),
    "prosody signs with another variable": _prosody_variable(
        "JWT_APP_SECRET", "${TURN_SECRET:?}"
    ),
    "the token's constant differs": _token_constant,
    "jicofo's XMPP domain differs": _in_service(
        "jicofo", "XMPP_DOMAIN: meet.jitsi", "XMPP_DOMAIN: meet.test"
    ),
    "jvb's XMPP domain differs": _in_service(
        "jvb", "XMPP_DOMAIN: meet.jitsi", "XMPP_DOMAIN: meet.test"
    ),
    "web's XMPP domain differs": _in_service(
        "web", "XMPP_DOMAIN: meet.jitsi", "XMPP_DOMAIN: meet.test"
    ),
    "prosody's MUC domain differs": _in_service(
        "prosody", "XMPP_MUC_DOMAIN: muc.meet.jitsi", "XMPP_MUC_DOMAIN: c.meet.jitsi"
    ),
    "jicofo's MUC domain differs": _in_service(
        "jicofo", "XMPP_MUC_DOMAIN: muc.meet.jitsi", "XMPP_MUC_DOMAIN: c.meet.jitsi"
    ),
    "web's MUC domain differs": _in_service(
        "web", "XMPP_MUC_DOMAIN: muc.meet.jitsi", "XMPP_MUC_DOMAIN: c.meet.jitsi"
    ),
    "web without its MUC domain": _in_service(
        "web", "      XMPP_MUC_DOMAIN: muc.meet.jitsi\n", ""
    ),
    "the constant of the MUC domain differs": _entry_constant(
        'XMPP_MUC_DOMAIN = "muc.meet.jitsi"', 'XMPP_MUC_DOMAIN = "c.meet.jitsi"'
    ),
    "prosody's TURN port differs": _in_service(
        "prosody", 'TURN_PORT: "3478"', 'TURN_PORT: "3479"'
    ),
    "coturn listens on another port": _in_service(
        "turn", "--listening-port=3478", "--listening-port=3479"
    ),
    "coturn listens on its default port": _in_service(
        "turn", '      - "--listening-port=3478"\n', ""
    ),
    "coturn publishes another UDP port": _in_service(
        "turn", '"3478:3478/udp"', '"3479:3478/udp"'
    ),
    "the constant of the STUN port differs": _entry_constant(
        "STUN_PORT = 3478", "STUN_PORT = 3479"
    ),
}

# planted clean change -> the change; each must pass.
CLEAN: dict[str, Callable[[Path], None]] = {
    "a required setting compose gives the app": _setting_from_compose,
}

COPIED = (
    PRIMER_YAML,
    "docker-compose.yml",
    SETTINGS_FILE,
    ENTRY_MODULE,
    *(module for module, _ in SECRET_FILES.values()),
)


def selftest(root: Path) -> int:
    """The tree must pass; each planted defect, in a copy, must not; each
    planted clean change must pass."""
    if collect(root):
        print("selftest: the tree itself does not pass", file=sys.stderr)
        return 1
    passed: list[str] = []
    wrong: list[str] = []
    for name, plant in {**DEFECTS, **CLEAN}.items():
        with tempfile.TemporaryDirectory() as tmp:
            copy = Path(tmp)
            for each in COPIED:
                (copy / each).parent.mkdir(parents=True, exist_ok=True)
                (copy / each).write_text((root / each).read_text(encoding="utf-8"))
            before = {
                each: (copy / each).read_text(encoding="utf-8") for each in COPIED
            }
            plant(copy)
            after = {each: (copy / each).read_text(encoding="utf-8") for each in COPIED}
            if before == after:
                print(f"selftest: defect {name!r} was not planted", file=sys.stderr)
                return 1
            found = collect(copy)
        if name in CLEAN:
            if found:
                wrong.append(f"{name}: {found[0]}")
            else:
                print(f"selftest: {name!r} passed")
        elif found:
            print(f"selftest: {name!r} refused: {found[0]}")
        else:
            passed.append(name)
    for name in passed:
        print(f"selftest: planted defect {name!r} passed", file=sys.stderr)
    for name in wrong:
        print(f"selftest: planted clean change refused -- {name}", file=sys.stderr)
    return 1 if passed or wrong else 0


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="python ci/check_config.py")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    return selftest(ROOT) if args.selftest else check(ROOT)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
