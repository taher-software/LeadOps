"""
LeadOps API: the FastAPI application and its startup / shutdown logic.

Run locally from `backend/` (settings are read from the environment or `backend/.env`):

    .venv/bin/uvicorn app.main:app --app-dir src --reload

Startup configures JSON logging and loads the settings, so the process refuses
to start when a required environment variable is missing instead of failing on
the first request. Shutdown sends the Pub/Sub messages still buffered in the
process before it exits. Every router is mounted here, and only here.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from .core.config import get_settings
from .core.logging import configure_logging
from .gcp import get_async_pubsub_client, get_pubsub_client
from .routers.handler import router as handler_router
from .routers.health import router as health_router
from .routers.leads import router as leads_router

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Prepare the process before the first request and clean up after the last one.

    Raises:
        pydantic.ValidationError: If a required setting is missing or invalid; the
            server then stops before accepting any request.
    """
    settings = get_settings()
    configure_logging(settings.log_level)
    logger.info("LeadOps API started", extra={"google_cloud_project": settings.google_cloud_project})
    yield
    _close_pubsub_clients()
    logger.info("LeadOps API stopped")


def _close_pubsub_clients() -> None:
    """Send the messages still buffered in this process, then stop the publishers.

    A published message waits in the SDK's in-memory buffer until its background
    thread sends it; that thread is killed with the process, so anything still
    buffered at shutdown would be lost without an error. Closing only sends what is
    left: messages already in Pub/Sub, and tasks already in Cloud Tasks, are not
    touched. Only clients that were created are closed, so shutdown never builds a
    new one.
    """
    for getter in (get_pubsub_client, get_async_pubsub_client):
        if getter.cache_info().currsize == 0:
            continue
        try:
            getter().close()
        except Exception:
            # Shutdown must finish even if one publisher fails to flush.
            logger.exception("Failed to close a Pub/Sub publisher at shutdown")


app = FastAPI(
    title="LeadOps API",
    description="AI-assisted commercial prospecting: targeting, enrichment, outreach and qualification.",
    version="0.1.0",
    lifespan=lifespan,
)

app.include_router(health_router)
app.include_router(leads_router)
app.include_router(handler_router)
