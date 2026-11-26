"""The backend refuses to start on a missing or empty environment."""

import pytest
from pydantic import ValidationError

from app.config import Settings
from tests.conftest import COMMIT, RELEASE

GOOD = {"PRIMER_RELEASE": RELEASE, "PRIMER_COMMIT": COMMIT}


def test_the_environment_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """Changed by DM-173: meet has one edition, fixed in the code, and reads
    no ``EDITION``; the settings are the build's two variables."""
    for name, value in GOOD.items():
        monkeypatch.setenv(name, value)
    settings = Settings()
    assert (settings.release, settings.commit) == (RELEASE, COMMIT)


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("PRIMER_RELEASE", ""),
        ("PRIMER_COMMIT", ""),
    ],
)
def test_an_unknown_or_empty_value_names_its_variable(name: str, value: str) -> None:
    """Changed by DM-173: the cases of ``EDITION`` went with the variable."""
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
