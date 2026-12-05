"""
Job `prospect_leads`: read the leads file of a launched prospection.

Trigger: `POST /leads/prospection` publishes it to Pub/Sub; Cloud Tasks may deliver it too.

Payload: `ProspectLeadsPayload {file_id}`.

Behavior: downloads the CSV from Drive, counts its leads and stores the completion marker
`job_runs/{job_id}`. A message for a file that is not running is ignored.

Idempotency: the key is `job_id`. A redelivered message whose marker is done redoes nothing.

Failure modes:
    - Functional (no retry): invalid payload; file refused by Drive or not a valid CSV. A refused
      file is marked `failed`, so that it can be corrected and launched again.
    - Transient (any other error, a failed write of `failed` included): 3 attempts.
    - Exhausted: returns None, the file stays `running` and the message is redelivered.

Nothing from the CSV is logged, returned or put in an error, except the number of rows.
"""

import csv
import io
import logging
from datetime import UTC, datetime
from typing import Any

import backoff
from pydantic import ValidationError

from ..gcp import AlreadyExists, DriveFileError, get_async_drive_client, get_async_firestore_client
from ..globals.enum import Collection, Status
from ..globals.error import Error, FunctionalJobError
from ..globals.job_message import JobMessage
from ..globals.job_run import JobRun, JobRunStatus
from ..globals.raw_leads import RawLeads, RawLeadsStatus
from ..globals.response import ApiResponse
from .payloads import ProspectLeadsPayload

logger = logging.getLogger(__name__)

REQUIRED_COLUMNS = ("email", "denomination")
COLUMNS = (
    "ident",
    "denomination",
    "activite",
    "telephone",
    "gouvernorat",
    "responsable",
    "email",
    "telephone_detail",
    "url",
)

# One row of the CSV: every column of COLUMNS, None when the file does not have it.
type Lead = dict[str, str | None]


def _log_giveup(details: Any) -> None:
    job: JobMessage = details["args"][0]
    error_type = type(details["exception"]).__name__
    logger.error("Job attempts exhausted", extra=_log_fields(job) | {"error_type": error_type})


# logger=None: the default log of backoff prints the message of the error.
@backoff.on_exception(
    backoff.expo, Exception, max_tries=3, on_giveup=_log_giveup, raise_on_giveup=False, logger=None
)
async def prospect_leads(job: JobMessage) -> ApiResponse:
    """Read the CSV of a running file and count its leads (see the module docstring)."""
    try:
        file_id = ProspectLeadsPayload.model_validate(job.payload).file_id
    except ValidationError as e:
        return _failed(job, type(e).__name__, "The payload of the job is invalid")

    raw_leads = None if await _is_done(job) else await _get_raw_leads(file_id)
    if raw_leads is None or raw_leads.status != RawLeadsStatus.RUNNING:
        logger.info("Job ignored: already done, or file not running", extra=_log_fields(job))
        return ApiResponse(data={"file_id": file_id})

    refusal: FunctionalJobError | None = None
    leads: list[Lead] = []
    try:
        leads = _read_leads(await _download(file_id))
    except FunctionalJobError as e:
        refusal = e
    if refusal is not None:
        await _mark_failed(raw_leads)
        return _failed(job, type(refusal).__name__, str(refusal))

    await _mark_done(job)
    logger.info("Job done", extra=_log_fields(job) | {"leads": len(leads)})
    return ApiResponse(data={"file_id": file_id, "leads": len(leads)})


async def _is_done(job: JobMessage) -> bool:
    document = await get_async_firestore_client().get_document(Collection.JOB_RUNS, job.job_id)
    return document is not None and JobRun.model_validate(document).status == JobRunStatus.DONE


async def _get_raw_leads(file_id: str) -> RawLeads:
    document = await get_async_firestore_client().get_document(Collection.RAW_LEADS, file_id)
    return RawLeads.model_validate(document)


async def _download(file_id: str) -> bytes:
    try:
        return await get_async_drive_client().download(file_id)
    except DriveFileError:
        raise FunctionalJobError(
            "Drive refused the file: it does not exist, access is denied, a quota is reached, or "
            "it is not a downloadable file (such as a Google Sheet). Provide a readable CSV file."
        ) from None


def _read_leads(content: bytes) -> list[Lead]:
    """Parse a UTF-8 (BOM accepted), comma separated CSV; other columns than COLUMNS are ignored.

    Raises:
        FunctionalJobError: If it is not such a CSV, or if a required column is missing.
    """
    try:
        reader = csv.DictReader(io.StringIO(content.decode("utf-8-sig"), newline=""))
        header = reader.fieldnames or []
        leads = [{column: row.get(column) for column in COLUMNS} for row in reader]
    except (UnicodeDecodeError, csv.Error):
        leads = None
    # Raised out of the `except`: a decoding error holds the content of the file.
    if leads is None:
        raise FunctionalJobError("The file is not a readable CSV file encoded in UTF-8")

    missing = [column for column in REQUIRED_COLUMNS if column not in header]
    if missing:
        raise FunctionalJobError(
            f"Missing column(s): {', '.join(missing)}. Provide a comma separated CSV file"
        )
    return leads


async def _mark_failed(raw_leads: RawLeads) -> None:
    """Change the status and `updated_at` only."""
    failed = raw_leads.model_copy(
        update={"status": RawLeadsStatus.FAILED, "updated_at": datetime.now(UTC)}
    )
    await get_async_firestore_client().update_document(
        Collection.RAW_LEADS,
        raw_leads.file_id,
        failed.model_dump(mode="json", include={"status", "updated_at"}),
    )


async def _mark_done(job: JobMessage) -> None:
    now = datetime.now(UTC)
    run = JobRun(job_type=job.job_type, status=JobRunStatus.DONE, created_at=now, updated_at=now)
    try:
        await get_async_firestore_client().create_document(
            Collection.JOB_RUNS, run.model_dump(mode="json"), document_id=job.job_id
        )
    except AlreadyExists:
        pass  # Stored by a duplicate delivery running at the same time.


def _failed(job: JobMessage, error_type: str, message: str) -> ApiResponse:
    logger.warning("Job failed, no retry", extra=_log_fields(job) | {"error_type": error_type})
    return ApiResponse(status=Status.FAILED, error=Error(type=error_type, message=message))


def _log_fields(job: JobMessage) -> dict[str, Any]:
    return {"job_id": job.job_id, "job_type": job.job_type.value}
