"""The app's factory for a server a test runs: keys from the test's file.

``uvicorn --factory tests.served:create_served_app`` builds meet as the
image's ``app.main:create_app`` does, with one difference: the consumer keys
come from the file ``KEYS_FILE_VARIABLE`` names, not from the secret file the
machine mounts at ``app.consumers.CONSUMER_KEYS_FILE``, which a test cannot
write. The image's own factory, with that path, is tested to refuse the start
without it (``tests/test_consumers.py``).
"""

import os
from pathlib import Path

from starlette.types import ASGIApp

from app.main import create_app

SERVED_FACTORY = "tests.served:create_served_app"
KEYS_FILE_VARIABLE = "MEET_TEST_CONSUMER_KEYS_FILE"


def create_served_app() -> ASGIApp:
    """``create_app()`` with the keys file of the test."""
    return create_app(keys_file=Path(os.environ[KEYS_FILE_VARIABLE]))
