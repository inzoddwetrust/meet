"""Settings of the running backend, read from the environment at start.

The build's two variables are required and non-empty; a missing one stops the
start with its name. ``PRIMER_RELEASE`` and ``PRIMER_COMMIT`` are build
arguments the image turns into its environment (contract 3 rule 19). The
edition of meet is one and fixed (``app.main.EDITION``): it is not read from
the environment.
"""

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """The environment of the app container."""

    model_config = SettingsConfigDict(populate_by_name=True, extra="ignore")

    release: str = Field(validation_alias="PRIMER_RELEASE", min_length=1)
    commit: str = Field(validation_alias="PRIMER_COMMIT", min_length=1)
