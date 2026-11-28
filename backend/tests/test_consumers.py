"""The consumer keys file: every state of it, and no key in any error or log
line (DM-174). Keys are made at run time (``new_key``): none is in the repo."""

import os
import subprocess
import sys
import traceback
from pathlib import Path

import pytest

from app.config import Settings
from app.consumers import (
    CONSUMER_KEYS_FILE,
    MIN_KEY_LENGTH,
    ConsumerKeysError,
    load,
    parse,
)
from app.main import create_app
from tests.conftest import BACKEND, new_key, settings_env
from tests.served import KEYS_FILE_VARIABLE, SERVED_FACTORY

SOURCE = "keys"


def _refused(text: str, *keys: str, reason: str) -> str:
    """Parse ``text``: refused for ``reason``, and no key of ``keys`` -- nor
    any line of the text -- in the message, its repr or its traceback."""
    with pytest.raises(ConsumerKeysError, match=reason) as caught:
        parse(text, SOURCE)
    shown = "".join(traceback.format_exception(caught.value)) + repr(caught.value)
    assert keys, "a refusal is checked against the keys of its text"
    for key in keys:
        assert key not in shown
    for line in text.splitlines():
        if line.strip() and not line.strip().startswith("#"):
            assert line.strip() not in shown
    return str(caught.value)


def test_a_good_file_resolves_each_key_to_its_consumer() -> None:
    current, following, other = new_key(), new_key(), new_key()
    consumers = parse(
        f"# consumers\n\n  alpha:{current}  \nalpha:{following}\nbeta-2:{other}\n",
        SOURCE,
    )
    assert consumers.ids == {"alpha", "beta-2"}
    assert consumers.resolve(current) == "alpha"
    assert consumers.resolve(following) == "alpha"
    assert consumers.resolve(other) == "beta-2"
    assert consumers.resolve(new_key()) is None
    assert consumers.resolve("") is None


def test_one_key_of_a_consumer_is_enough() -> None:
    key = new_key()
    consumers = parse(f"alpha:{key}\n", SOURCE)
    assert consumers.ids == {"alpha"}
    assert consumers.resolve(key) == "alpha"


def test_a_key_is_split_off_at_the_first_colon_and_may_hold_more() -> None:
    key = new_key() + ":" + new_key()
    assert parse(f"alpha:{key}", SOURCE).resolve(key) == "alpha"


def test_a_key_of_any_characters_but_whitespace_is_taken() -> None:
    """Keys are minted by Primer: their alphabet is not meet's to decide."""
    key = "!$%&()*+,./;<=>?@[]^`{|}~" + "x" * MIN_KEY_LENGTH
    assert parse(f"alpha:{key}", SOURCE).resolve(key) == "alpha"


def test_a_key_of_exactly_the_least_length_is_taken() -> None:
    key = "k" * MIN_KEY_LENGTH
    assert parse(f"alpha:{key}", SOURCE).resolve(key) == "alpha"


def test_an_empty_file_is_refused() -> None:
    with pytest.raises(ConsumerKeysError, match="no consumer"):
        parse("", SOURCE)


def test_a_file_of_comments_and_blank_lines_is_refused() -> None:
    with pytest.raises(ConsumerKeysError, match="no consumer"):
        parse(f"# alpha:{new_key()}\n\n   \n", SOURCE)


def test_a_line_without_a_separator_is_refused_by_its_number() -> None:
    key = new_key()
    message = _refused(f"# c\nalpha{key}\n", key, reason="line 2 has no ':'")
    assert SOURCE in message


def test_an_empty_consumer_id_is_refused() -> None:
    key = new_key()
    _refused(f":{key}\n", key, reason="line 1: the consumer id is empty")


def test_a_consumer_id_out_of_form_is_refused_and_not_shown() -> None:
    """The id is not shown either: a key written first would be the id."""
    key, swapped = new_key(), "K" + new_key()
    _refused(f"Alpha:{key}\n", key, reason="line 1: the consumer id")
    _refused(f"{swapped}:alpha\n", swapped, reason="line 1: the consumer id")


def test_an_empty_key_is_refused() -> None:
    _refused("alpha:\n", "alpha:", reason="line 1: the key is shorter")


def test_a_key_shorter_than_the_least_is_refused() -> None:
    key = "k" * (MIN_KEY_LENGTH - 1)
    _refused(f"alpha:{key}\n", key, reason="line 1: the key is shorter")


def test_a_key_with_whitespace_inside_is_refused() -> None:
    key = new_key() + " " + new_key()
    _refused(f"alpha:{key}\n", key, reason="holds whitespace")


def test_a_third_key_of_a_consumer_is_refused() -> None:
    keys = [new_key() for _ in range(3)]
    text = "".join(f"alpha:{k}\n" for k in keys)
    _refused(text, *keys, reason=r"'alpha' has more than 2 keys \(lines 1, 2, 3\)")


def test_one_key_of_two_consumers_is_refused() -> None:
    key = new_key()
    _refused(
        f"alpha:{key}\nbeta:{key}\n",
        key,
        reason="lines 1 and 2 give one key to two consumers",
    )


def test_a_line_twice_is_refused() -> None:
    key = new_key()
    _refused(f"alpha:{key}\nalpha:{key}\n", key, reason="line 2 repeats line 1")


def test_one_key_twice_to_one_consumer_is_refused() -> None:
    key = new_key()
    _refused(
        f"alpha:{key}\nalpha: {key}\n",
        key,
        reason="give consumer 'alpha' one key twice",
    )


def test_a_missing_file_is_refused_by_its_path(tmp_path: Path) -> None:
    missing = tmp_path / "consumer_keys"
    with pytest.raises(ConsumerKeysError, match=f"{missing}: no such file"):
        load(missing)


def test_a_file_not_utf8_is_refused_and_no_byte_of_it_shown(tmp_path: Path) -> None:
    file = tmp_path / "consumer_keys"
    file.write_bytes(b"alpha:" + b"\xff" * 40 + b"\n")
    with pytest.raises(ConsumerKeysError, match="not UTF-8") as caught:
        load(file)
    shown = "".join(traceback.format_exception(caught.value))
    assert "0xff" not in shown
    assert "position" not in shown


def test_a_good_file_loads(keys_file: Path) -> None:
    assert load(keys_file).ids == {"alpha"}


def test_the_app_refuses_to_build_on_a_bad_file(
    tmp_path: Path, settings: Settings
) -> None:
    file = tmp_path / "consumer_keys"
    key = new_key()
    file.write_text(f"alpha {key}\n", encoding="utf-8")
    with pytest.raises(ConsumerKeysError, match="line 1 has no ':'") as caught:
        create_app(settings, "postgresql+asyncpg://unused@127.0.0.1/x_test", file)
    assert key not in "".join(traceback.format_exception(caught.value))


def test_the_app_reads_the_secret_file_by_default() -> None:
    """Without an argument, ``create_app`` reads the path the machine mounts
    the secret file at -- the path of primer.yaml (ci/check_config.py)."""
    assert create_app.__defaults__ is not None
    assert create_app.__defaults__[-1] == CONSUMER_KEYS_FILE
    assert str(CONSUMER_KEYS_FILE) == "/run/secrets/consumer_keys"


def _start(factory: str, env_extra: dict[str, str]) -> subprocess.CompletedProcess[str]:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONUNBUFFERED"}
    # Changed by DM-176: the whole environment of the app, so that only the
    # keys file decides whether it starts.
    env.update(settings_env(), **env_extra)
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "--factory",
            factory,
            "--port",
            "1",
            "--log-config",
            "logging.json",
        ],
        cwd=BACKEND,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_the_image_command_does_not_start_without_the_secret_file() -> None:
    """The image's own server command, with no secret file mounted: no start,
    and the reason names the path."""
    if CONSUMER_KEYS_FILE.exists():
        pytest.fail(f"{CONSUMER_KEYS_FILE} exists here: the test needs it absent")
    done = _start("app.main:create_app", {})
    assert done.returncode != 0
    assert f"{CONSUMER_KEYS_FILE}: no such file" in done.stdout + done.stderr


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("no separator", "alpha {key}\n"),
        ("a third key", "alpha:{key}\nalpha:{key}x\nalpha:{key}y\n"),
        ("one key of two consumers", "alpha:{key}\nbeta:{key}\n"),
    ],
)
def test_no_key_reaches_the_log_of_a_refused_start(
    name: str, text: str, tmp_path: Path
) -> None:
    key = new_key()
    file = tmp_path / "consumer_keys"
    file.write_text(text.format(key=key), encoding="utf-8")
    done = _start(SERVED_FACTORY, {KEYS_FILE_VARIABLE: str(file)})
    assert done.returncode != 0, name
    output = done.stdout + done.stderr
    assert "ConsumerKeysError" in output
    assert key not in output
