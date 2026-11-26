"""The places of one configuration agree: ``primer.yaml``, compose, ``Settings``.

    python ci/check_config.py              check, print every problem
    python ci/check_config.py --selftest   planted defects must be refused

A key of the configuration lives in several places at once (par0 14): ``env``
of ``primer.yaml``, the compose file, the settings of the app. ``pridem check``
reads ``primer.yaml`` and compose each by the machine's rules, but not every
place against the others. This check does, four ways:

a) every key of ``env`` is a variable of the compose file of a stack (``${KEY``)
   or a secret file (``asked`` with ``file``: no variable, read by its path);
b) the ``app`` service and every ``test.services`` of a stack are services of
   its compose file -- the machine finds a missing one only on a box
   (``test-service-unknown``), not in ``pridem check``;
c) every required field of ``Settings`` (no default) comes in the environment
   of the ``app`` service in compose, or is one the machine sets itself
   (``MACHINE_SETS``, each with its source);
d) every secret file of ``env`` is read by the code at its ``file.path``: the
   constant ``SECRET_FILES`` names for it holds that same path, and no
   constant there stands for a key ``env`` does not declare as a file.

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
    """(d): every secret file of ``env`` is read at its path, and only they."""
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
    for entry, raw in stacks.items():
        stack = _mapping(raw, f"stacks.{entry}")
        compose_file = str(stack.get("compose", ""))
        compose = _load(root / compose_file)
        services = _mapping(compose.get("services", {}), f"{compose_file} services")
        used |= {m.group(1) for s in _strings(compose) for m in VARIABLE.finditer(s)}

        app = _mapping(stack.get("app", {}), f"stacks.{entry}.app")
        app_service = app.get("service")
        if app_service not in services:
            problems.append(
                f"stacks.{entry}.app.service {app_service!r}"
                f" is not a service of {compose_file}"
            )
        else:
            app_env |= _environment(_mapping(services[app_service], "app"))
        test = _mapping(stack.get("test", {}), f"stacks.{entry}.test")
        needed = test.get("services", [])
        for name in needed if isinstance(needed, list) else [needed]:
            if name not in services:
                problems.append(
                    f"stacks.{entry}.test.services {name!r}"
                    f" is not a service of {compose_file}"
                )

    for key, raw in env.items():
        source = _mapping(raw, f"env.{key}")
        if "file" in source:
            continue
        if key not in used:
            problems.append(f"env.{key} is no variable of any compose file")
    problems += secret_file_problems(root, env)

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


def _test_service_unknown(root: Path) -> None:
    file = root / PRIMER_YAML
    text = file.read_text(encoding="utf-8")
    file.write_text(
        text.replace("services: [db]", "services: [postgres]", 1), encoding="utf-8"
    )


def _app_unknown(root: Path) -> None:
    file = root / PRIMER_YAML
    text = file.read_text(encoding="utf-8")
    file.write_text(text.replace("service: app,", "service: api,", 1), encoding="utf-8")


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


# planted defect -> the change that plants it in a copy; each must be refused.
DEFECTS: dict[str, Callable[[Path], None]] = {
    "a key of env no compose file uses": _unused_key,
    "test.services naming no service": _test_service_unknown,
    "app.service naming no service": _app_unknown,
    "a required setting no one sets": _setting_without_variable,
    "a secret file no code reads": _secret_file_unread,
    "the code reads a secret file at another path": _secret_file_other_path,
    "the code reads a secret file env does not declare": _secret_file_undeclared,
}

# planted clean change -> the change; each must pass.
CLEAN: dict[str, Callable[[Path], None]] = {
    "a required setting compose gives the app": _setting_from_compose,
}

COPIED = (
    PRIMER_YAML,
    "docker-compose.yml",
    SETTINGS_FILE,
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
