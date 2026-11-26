"""The ASGI application: ``uvicorn --factory app.main:create_app``.

The factory returns the app inside the request-id middleware of
``primer_report`` (``PrimerReport.install``), not the ``FastAPI`` object.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial

from fastapi import FastAPI
from starlette.types import ASGIApp

from app.config import Settings
from app.database import at_head, database_url, make_engine, read_revision, script_head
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


def create_app(settings: Settings | None = None, url: str | None = None) -> ASGIApp:
    """Build the app; settings and database URL default to the environment."""
    settings = settings or Settings()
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
                "ctx": {"edition": EDITION, "script_head": head},
            },
        )
        yield
        await engine.dispose()

    app = FastAPI(title=SERVICE, lifespan=lifespan)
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
