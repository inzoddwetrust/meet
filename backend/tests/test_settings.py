"""The backend refuses to start on a missing or empty environment."""

import pytest
from pydantic import ValidationError

from app.config import Settings
from tests.conftest import COMMIT, PUBLIC_HOST, RELEASE, settings_env

# Changed by DM-176: the signing secret and meet's host join the build's two.
GOOD = settings_env()


def test_the_environment_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Changed by DM-173: meet has one edition, fixed in the code, and reads
    no ``EDITION``; the settings are the build's two variables."""
    for name, value in GOOD.items():
        monkeypatch.setenv(name, value)
    settings = Settings()
    assert (settings.release, settings.commit) == (RELEASE, COMMIT)
    assert settings.jwt_secret.get_secret_value() == GOOD["MEET_JWT_SECRET"]
    assert settings.public_host == PUBLIC_HOST
    assert GOOD["MEET_JWT_SECRET"] not in repr(settings)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PRIMER_RELEASE", ""),
        ("PRIMER_COMMIT", ""),
        ("MEET_JWT_SECRET", ""),
        ("MEET_JWT_SECRET", "s" * 31),
        ("MEET_PROSODY_SECRET", ""),
        ("MEET_PROSODY_SECRET", "s" * 31),
        ("MEET_PUBLIC_HOST", ""),
        ("MEET_PUBLIC_HOST", "https://meet.test"),
        ("MEET_PUBLIC_HOST", "meet.test/http-bind"),
        ("MEET_PUBLIC_HOST", "meet.test:443"),
        ("MEET_PUBLIC_HOST", "-meet.test"),
        ("MEET_PUBLIC_HOST", "a" * 64 + ".test"),
        ("MEET_PUBLIC_HOST", ".".join(["a" * 60] * 5)),
    ],
)
def test_an_unknown_or_empty_value_names_its_variable(name: str, value: str) -> None:
    """Changed by DM-173: the cases of ``EDITION`` went with the variable.

    Changed by DM-176: the signing secret -- 32 characters at least -- and
    meet's host -- a host name only, no scheme, port or path. Changed by
    DM-179: prosody's secret, 32 characters at least too."""
    with pytest.raises(ValidationError, match=name):
        Settings.model_validate({**GOOD, name: value})


@pytest.mark.parametrize("name", sorted(GOOD))
def test_a_missing_variable_is_named(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Changed by DM-173: the case of ``EDITION`` went with the variable."""
    for other, value in GOOD.items():
        if other == name:
            monkeypatch.delenv(other, raising=False)
        else:
            monkeypatch.setenv(other, value)
    with pytest.raises(ValidationError, match=name):
        Settings()
