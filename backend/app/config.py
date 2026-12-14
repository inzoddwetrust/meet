"""Settings of the running backend, read from the environment at start.

The build's two variables are required and non-empty; a missing one stops the
start with its name. ``PRIMER_RELEASE`` and ``PRIMER_COMMIT`` are build
arguments the image turns into its environment (contract 3 rule 19). The
edition of meet is one and fixed (``app.main.EDITION``): it is not read from
the environment.

The entry tokens (DM-176): ``MEET_JWT_SECRET`` signs them -- minted by the
machine, never shown (``SecretStr``); ``MEET_PUBLIC_HOST`` is the host of
meet's own domain (``domains.meet`` of the passport), where a client reaches
the signalling: a host name only, no scheme, port or path.
"""

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

# A host name: labels of letters, digits and hyphens, not at an end, joined by
# dots; at most 253 characters (the field's max_length).
LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
HOST = rf"^{LABEL}(?:\.{LABEL})*$"


class Settings(BaseSettings):
    """The environment of the app container."""

    model_config = SettingsConfigDict(populate_by_name=True, extra="ignore")

    release: str = Field(validation_alias="PRIMER_RELEASE", min_length=1)
    commit: str = Field(validation_alias="PRIMER_COMMIT", min_length=1)
    # 32 characters at least: an HMAC-SHA256 key shorter than its hash is weak.
    jwt_secret: SecretStr = Field(validation_alias="MEET_JWT_SECRET", min_length=32)
    # The secret prosody calls app's internal path with (DM-179): minted.
    prosody_secret: SecretStr = Field(
        validation_alias="MEET_PROSODY_SECRET", min_length=32
    )
    public_host: str = Field(
        validation_alias="MEET_PUBLIC_HOST", max_length=253, pattern=HOST
    )
