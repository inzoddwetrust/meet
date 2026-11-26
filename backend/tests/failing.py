"""The app's factory with one route that fails, for the server's tests.

``uvicorn --factory tests.failing:create_failing_app`` serves meet as
``tests.served:create_served_app`` builds it, plus ``FAILING_PATH``, which raises: the
service itself has no route that fails, and the failure of a request is what
its ``500`` and its log line are tested on.
"""

from fastapi import FastAPI
from starlette.types import ASGIApp

from primer_report import RequestIdMiddleware
from tests.served import create_served_app

FAILING_FACTORY = "tests.failing:create_failing_app"
FAILING_PATH = "/probe/failing"
FAILING_MESSAGE = "a request the application fails"


def create_failing_app() -> ASGIApp:
    """``create_served_app()`` with ``FAILING_PATH`` added to its FastAPI app.

    Changed by DM-174: built on the test's keys file (``tests.served``), as
    ``create_app()`` now reads the consumer keys at start."""
    served = create_served_app()
    inner = served.app if isinstance(served, RequestIdMiddleware) else served
    if not isinstance(inner, FastAPI):
        raise TypeError(f"create_app gave {type(served).__name__}, no FastAPI app")

    @inner.get(FAILING_PATH)
    async def failing() -> None:
        raise RuntimeError(FAILING_MESSAGE)

    return served
