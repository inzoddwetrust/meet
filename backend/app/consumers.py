"""The consumers of meet and their keys, read once at start from a secret file.

The file is ``MEET_CONSUMER_KEYS`` of ``primer.yaml`` -- ``asked`` with a
``file`` -- which the machine mounts read-only at ``CONSUMER_KEYS_FILE``,
0600, owned by the user of the service (contract 3, additions 1.39). Its
form, one consumer key per line::

    # a comment; blank lines are skipped, spaces at the ends are cut
    <consumer id>:<key>

The line is split at its first ``:``. A consumer id is
``[a-z0-9][a-z0-9_-]{0,62}``; a key has no whitespace and at least
``MIN_KEY_LENGTH`` characters, any other character allowed: the keys are
minted by Primer. A consumer has one or two keys -- the current and the next.
A file with no consumer, a malformed line, a third key of a consumer, one key
of two consumers or a line twice refuses the start: ``ConsumerKeysError``
names the file, the line numbers and the reason -- never a key and never the
text of a line, which may hold one.
"""

import hmac
import re
from dataclasses import dataclass
from pathlib import Path

# The path of the secret file in the container: the same as ``file.path`` of
# MEET_CONSUMER_KEYS in primer.yaml (ci/check_config.py checks the two agree).
CONSUMER_KEYS_FILE = Path("/run/secrets/consumer_keys")

CONSUMER_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
MIN_KEY_LENGTH = 32
MAX_KEYS = 2
SEPARATOR = ":"
COMMENT = "#"


class ConsumerKeysError(Exception):
    """The consumer keys file cannot be used; the message holds no key."""


@dataclass(frozen=True)
class Consumers:
    """The keys of every consumer, by which a request is known to be theirs."""

    keys: tuple[tuple[str, bytes], ...]

    @property
    def ids(self) -> frozenset[str]:
        return frozenset(consumer for consumer, _ in self.keys)

    def resolve(self, key: str) -> str | None:
        """The consumer whose key ``key`` is, or ``None``.

        Every key is compared in constant time, all of them, whichever
        matches: the time of an answer does not tell how close a guess was.
        """
        given = key.encode()
        found: str | None = None
        for consumer, known in self.keys:
            if hmac.compare_digest(given, known):
                found = consumer
        return found


def parse(text: str, source: str) -> Consumers:
    """The consumers of the file text ``text``; ``source`` names it in errors."""
    lines: dict[str, list[int]] = {}
    owner: dict[str, tuple[str, int]] = {}
    keys: list[tuple[str, bytes]] = []
    seen: dict[str, int] = {}
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith(COMMENT):
            continue
        if line in seen:
            raise ConsumerKeysError(
                f"{source}: line {number} repeats line {seen[line]}"
            )
        seen[line] = number
        consumer, separator, key = line.partition(SEPARATOR)
        if not separator:
            raise ConsumerKeysError(
                f"{source}: line {number} has no '{SEPARATOR}' between"
                " a consumer id and a key"
            )
        consumer, key = consumer.strip(), key.strip()
        if not CONSUMER_ID.fullmatch(consumer):
            raise ConsumerKeysError(
                f"{source}: line {number}: the consumer id is empty or not"
                f" {CONSUMER_ID.pattern}"
            )
        if len(key) < MIN_KEY_LENGTH or any(c.isspace() for c in key):
            raise ConsumerKeysError(
                f"{source}: line {number}: the key is shorter than"
                f" {MIN_KEY_LENGTH} characters or holds whitespace"
            )
        if key in owner:
            raise ConsumerKeysError(
                f"{source}: lines {owner[key][1]} and {number} give one key"
                " to two consumers"
                if owner[key][0] != consumer
                else f"{source}: lines {owner[key][1]} and {number} give"
                f" consumer {consumer!r} one key twice"
            )
        owner[key] = (consumer, number)
        lines.setdefault(consumer, []).append(number)
        if len(lines[consumer]) > MAX_KEYS:
            numbers = ", ".join(str(n) for n in lines[consumer])
            raise ConsumerKeysError(
                f"{source}: consumer {consumer!r} has more than {MAX_KEYS} keys"
                f" (lines {numbers})"
            )
        keys.append((consumer, key.encode()))
    if not keys:
        raise ConsumerKeysError(f"{source}: no consumer")
    return Consumers(keys=tuple(keys))


def load(path: Path) -> Consumers:
    """The consumers of the file at ``path``; a file that cannot be used
    stops the start with ``ConsumerKeysError``."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConsumerKeysError(f"{path}: no such file") from None
    except PermissionError:
        raise ConsumerKeysError(f"{path}: not readable by this process") from None
    except UnicodeDecodeError:
        raise ConsumerKeysError(f"{path}: not UTF-8") from None
    return parse(text, str(path))
