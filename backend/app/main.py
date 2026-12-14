"""The ASGI application: ``uvicorn --factory app.main:create_app``.

The factory returns the app inside the request-id middleware of
``primer_report`` (``PrimerReport.install``), not the ``FastAPI`` object.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

from fastapi import FastAPI
from starlette.types import ASGIApp

from app.api import install_api
from app.config import Settings
from app.consumers import CONSUMER_KEYS_FILE, load
from app.database import at_head, database_url, make_engine, read_revision, script_head
from app.internal import install_internal
from app.store import report_loop_end, run_term_closing
from primer_report import Limits, PrimerReport, Seams

SERVICE = "meet"

# The one edition of meet and its modules, reported in /health (agreed with
# Primer 24.11). A service declares no editions in primer.yaml, so neither is
# read from the environment.
EDITION = "standard"
MODULES = ("meetings", "entry", "events")

# The largest request body the backend accepts, reported in /health.limits
# for the machine to compare with the max_body of a route of primer.yaml.
MAX_UPLOAD_MB = 1

logger = logging.getLogger(__name__)


def create_app(
    settings: Settings | None = None,
    url: str | None = None,
    keys_file: Path = CONSUMER_KEYS_FILE,
) -> ASGIApp:
    """Build the app; settings and database URL default to the environment,
    the consumer keys to the secret file. A keys file that cannot be used
    stops the build with ``ConsumerKeysError``, which holds no key."""
    settings = settings or Settings()
    consumers = load(keys_file)
    engine = make_engine(url or database_url())
    head = script_head()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        logger.info(
            "edition %s, migrations head %s",
            EDITION,
            head,
            extra={
                "event": "app.started",
                "ctx": {
                    "edition": EDITION,
                    "script_head": head,
                    "consumers": len(consumers.ids),
                },
            },
        )
        # The closing of terms (DM-215): runs while the app runs, stops
        # before the engine goes; a batch it was in rolls back whole.
        closing = asyncio.create_task(run_term_closing(engine))
        closing.add_done_callback(report_loop_end)
        try:
            yield
        finally:
            closing.cancel()
            await asyncio.gather(closing, return_exceptions=True)
            await engine.dispose()

    app = FastAPI(title=SERVICE, lifespan=lifespan)
    app.state.consumers = consumers
    install_api(app, engine, settings)
    install_internal(app, settings.prosody_secret.get_secret_value())
    report = PrimerReport(
        service=SERVICE,
        release=settings.release,
        commit=settings.commit,
        edition=EDITION,
        modules=list(MODULES),
        limits=Limits(max_upload_mb=MAX_UPLOAD_MB),
        # meet provides no seam and requires none: consumers reach it over
        # its API, not by the machine's seams.
        seams=Seams(provides=[], requires_satisfied=True),
        db=partial(read_revision, engine),
        head_checks={"schema": at_head(head)},
        details=lambda: {"script_head": head},
    )
    return report.install(app)
