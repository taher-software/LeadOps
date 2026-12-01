import logging
from datetime import UTC, datetime

from fastapi import HTTPException, status

from ...async_jobs.payloads import ProspectLeadsPayload
from ...gcp import AlreadyExists, get_async_firestore_client, get_async_pubsub_client
from ...globals.enum import Collection, JobType
from ...globals.job_message import JobMessage
from ...globals.raw_leads import RawLeads, RawLeadsStatus
from .modelsOut import ProspectionLaunched

logger = logging.getLogger(__name__)


async def launch_prospection(file_id: str) -> ProspectionLaunched:
    """Register the file as running, then publish its prospection job.

    A failed publish leaves the file failed, so that it can be launched again at once.

    Raises:
        HTTPException: 409 if the file is already running or completed.
    """
    raw_leads = await _register_launch(file_id)
    try:
        job_id = await _publish_prospection(file_id)
    except Exception:
        await _mark_failed(raw_leads)
        raise
    return ProspectionLaunched(file_id=file_id, job_id=job_id)


async def _register_launch(file_id: str) -> RawLeads:
    """Create the file's document, or set a failed one back to running."""
    db = get_async_firestore_client()
    document = await db.get_document(Collection.RAW_LEADS, file_id)

    if document is None:
        now = datetime.now(UTC)
        raw_leads = RawLeads(
            file_id=file_id, status=RawLeadsStatus.RUNNING, created_at=now, updated_at=now
        )
        try:
            await db.create_document(
                Collection.RAW_LEADS, raw_leads.model_dump(mode="json"), document_id=file_id
            )
        except AlreadyExists:
            # Another launch of the same file created it since the read.
            raise _already_launched() from None
        return raw_leads

    raw_leads = RawLeads.model_validate(document)
    if raw_leads.status != RawLeadsStatus.FAILED:
        raise _already_launched()
    return await _set_status(raw_leads, RawLeadsStatus.RUNNING)


async def _set_status(raw_leads: RawLeads, new_status: RawLeadsStatus) -> RawLeads:
    """Change the status and `updated_at` only."""
    updated = RawLeads.model_validate(
        raw_leads.model_dump() | {"status": new_status, "updated_at": datetime.now(UTC)}
    )
    await get_async_firestore_client().update_document(
        Collection.RAW_LEADS,
        raw_leads.file_id,
        updated.model_dump(mode="json", include={"status", "updated_at"}),
    )
    return updated


async def _mark_failed(raw_leads: RawLeads) -> None:
    """Mark the launch failed; never raises, so that the publish error reaches the caller."""
    try:
        await _set_status(raw_leads, RawLeadsStatus.FAILED)
    except Exception as e:
        logger.error(
            "Could not mark the prospection as failed after a publish error",
            extra={"file_id": raw_leads.file_id, "error_type": type(e).__name__},
        )


def _already_launched() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="The prospection of this file is already running or completed",
    )


async def _publish_prospection(file_id: str) -> str:
    """Publish a `prospect_leads` job for the file to Pub/Sub and return its new job id.

    Raises:
        Exception: Any publish error, unchanged (see `PubSubClient.publish`).
    """
    job = JobMessage(
        job_type=JobType.PROSPECT_LEADS,
        payload=ProspectLeadsPayload(file_id=file_id).model_dump(mode="json"),
    )
    await get_async_pubsub_client().publish(job, **job.attributes)
    return job.job_id
