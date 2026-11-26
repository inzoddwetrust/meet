"""No word of a consumer of meet in the repository (par0 3 item 3, par0 10).

    python ci/check_consumer_words.py              check, print every finding
    python ci/check_consumer_words.py --selftest   planted defects must be found

meet speaks of meetings, rooms, participants, roles and events; the words of
its consumers' businesses are in none of its code, schemas, migrations, API,
logs or tests. A word is found from the start of a word, any case, anything on
its right. A word starts (``starts_word``) at the start of a line, after any
character that is not a letter (``_`` and digits too: ``max_students``), where
a lower-case letter turns upper (``meetingBooking``) and where an upper-case
run ends before a capitalized word (``HTTPBooking``); letters are Unicode,
Cyrillic too. So ``velo`` finds ``velo-dev`` and ``VELO2026``, not
``develop`` or ``envelope``; ``practic`` finds ``practical`` and ``velo`` finds
``velocity`` too, which is accepted (the gate's answer, DM-173).

Searched: the path and the text of every file git lists, tracked or new and
not ignored (``git ls-files --cached --others --exclude-standard``), but this
file, which holds the words. A file that is not UTF-8 is a finding, not a file
skipped; a listing with no file is a finding too: a check that reads nothing
proves nothing.
"""

import argparse
import re
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SELF = "ci/check_consumer_words.py"

WORDS = (
    "practice",
    "booking",
    "master",
    "student",
    "school",
    "velo",
    "practic",
    "практик",
    "брон",
    "мастер",
    "ученик",
    "школ",
)

# Every place one of the words begins, overlapping; whether a word starts
# there is decided by starts_word.
AT = re.compile("(?=(" + "|".join(re.escape(w) for w in WORDS) + "))", re.IGNORECASE)


def starts_word(text: str, at: int) -> bool:
    """Whether a word starts at ``at`` of ``text``."""
    if at == 0:
        return True
    before, first = text[at - 1], text[at]
    if not before.isalpha():
        return True
    if before.islower() and first.isupper():
        return True
    after = text[at + 1] if at + 1 < len(text) else ""
    return before.isupper() and first.isupper() and after.islower()


def found(text: str) -> list[str]:
    """The words of a consumer that start a word in ``text``."""
    return [m.group(1) for m in AT.finditer(text) if starts_word(text, m.start())]


def listed(root: Path) -> list[str]:
    """The files git lists under ``root``: tracked, and new but not ignored."""
    # git by its name on PATH, as the runner and the owner have it
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],  # noqa: S607
        cwd=root,
        capture_output=True,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(
            f"git ls-files exited {result.returncode}: {result.stderr.decode()}"
        )
    return sorted({p for p in result.stdout.decode("utf-8").split("\0") if p})


def scan(files: Sequence[tuple[str, bytes | None]]) -> list[str]:
    """Every finding in ``files`` -- (path, content; ``None`` -- not there)."""
    findings: list[str] = []
    checked = 0
    for path, content in files:
        if path == SELF:
            continue
        checked += 1
        findings += [f"{path}: path has {word!r}" for word in found(path)]
        if content is None:
            findings.append(f"{path}: listed, but not there to read")
            continue
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            findings.append(f"{path}: not UTF-8, cannot be read for words")
            continue
        for number, line in enumerate(text.splitlines(), start=1):
            findings += [f"{path}:{number}: {word!r}" for word in found(line)]
    if checked == 0:
        findings.append("no file to read: nothing was checked")
    return findings


def _read(root: Path, path: str) -> bytes | None:
    file = root / path
    return file.read_bytes() if file.is_file() else None


def tree(root: Path) -> list[tuple[str, bytes | None]]:
    """The listed files of ``root`` with their content."""
    return [(path, _read(root, path)) for path in listed(root)]


def check(root: Path) -> int:
    """Print every finding; 1 if there is any."""
    files = tree(root)
    findings = scan(files)
    for finding in findings:
        print(finding, file=sys.stderr)
    if not findings:
        print(f"{len(files) - 1} files, no word of a consumer")
    return 1 if findings else 0


# name -> (files added to the tree, whether a finding is due)
CASES: dict[str, tuple[list[tuple[str, bytes | None]], bool]] = {
    **{
        f"text {word!r}": ([("planted.txt", f"x = 1  # {word}\n".encode())], True)
        for word in WORDS
    },
    **{
        f"path {word!r}": ([(f"planted/{word}_x.py", b"x = 1\n")], True)
        for word in WORDS
    },
    **{
        name: ([("planted.txt", f"x {name}\n".encode())], True)
        for name in (
            "max_students",
            "meetingBooking",
            "HTTPBooking",
            "velo-dev",
            "consumer_booking_id",
            "ученик_id",
        )
    },
    "upper case": ([("planted.txt", b"VELO2026\n")], True),
    "cyrillic upper case": ([("planted.txt", "ШКОЛА\n".encode())], True),
    "practical": ([("planted.txt", b"a practical note\n")], True),
    "not UTF-8": ([("planted.bin", b"\xff\xfe\x00")], True),
    "listed, not there": ([("planted.txt", None)], True),
    "the guard under another path": (
        [("ci/copy_of_the_guard.py", (ROOT / SELF).read_bytes())],
        True,
    ),
    **{
        name: ([("planted.txt", f"x {name}\n".encode())], False)
        for name in ("develop", "envelope")
    },
}


def selftest(root: Path) -> int:
    """The tree must pass, an empty listing must not; each planted defect
    must be found and each planted clean text must not."""
    files = tree(root)
    if SELF not in {path for path, _ in files}:
        print(f"selftest: {SELF} is not listed: the exclusion is untested")
        return 1
    if scan(files):
        print("selftest: the tree itself does not pass", file=sys.stderr)
        return 1
    if not scan([]):
        print("selftest: an empty listing passed", file=sys.stderr)
        return 1
    wrong: list[str] = []
    for name, (added, due) in CASES.items():
        found = scan([*files, *added])
        if bool(found) != due:
            wrong.append(name)
        else:
            print(f"selftest: {name!r} {'found: ' + found[0] if found else 'passed'}")
    for name in wrong:
        print(f"selftest: planted case {name!r} came out wrong", file=sys.stderr)
    return 1 if wrong else 0


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(prog="python ci/check_consumer_words.py")
    parser.add_argument("--selftest", action="store_true")
    args = parser.parse_args(argv)
    return selftest(ROOT) if args.selftest else check(ROOT)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
