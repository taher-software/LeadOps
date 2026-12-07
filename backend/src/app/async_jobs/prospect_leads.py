"""
Job `prospect_leads`: email the Azibodin invitation to the next batch of a leads file.

Trigger: `POST /leads/prospection` publishes it to Pub/Sub; Cloud Tasks may deliver it too.

Payload: `ProspectLeadsPayload {file_id}`.

Behavior:
    1. A redelivered message whose marker `job_runs/{job_id}` is done, or a message for a file
       whose `raw_leads/{file_id}` is not `running`, is answered `data {file_id}`, nothing done.
    2. Downloads the CSV from Drive and reads it (UTF-8, BOM accepted, comma separated, `email`
       and `denomination` columns required). Row 1 is the first data row.
    3. Batch: rows `index` to `index + 49` (`index` of `raw_leads`). Every row of the batch counts
       in the 50, whether an email is sent or not.
    4. Each row, in order: the address is trimmed and lower-cased; an empty or invalid one (not
       exactly one `@`, any whitespace (tab and non-breaking space included), `,`, `;` or `/`,
       nothing before the `@`, no `.` in the domain, or a domain starting or ending with `.`) is
       not sent. Otherwise the invitation is sent with the idempotency key of the address; an
       address refused by the provider is not sent and the next row goes on. Two consecutive
       send calls are spaced by `EMAIL_SEND_INTERVAL_SECONDS` (default 0.6 s; none before the
       first call, none for a row skipped without calling the provider): Resend allows about 2
       requests per second by default, and a rate-limit answer is a transient error that
       restarts the batch from its first row.
    5. `raw_leads`: `index` = first row not processed, `updated_at`; `completed` when no row is
       left (a header-only file included), otherwise still `running`.
    6. Stores the completion marker and answers `data {file_id, sent, not_sent}`, `not_sent` being
       the rows of the batch with no accepted email.

Idempotency: the job key is `job_id` (completion marker, checked first). The email key is the
sha256 of the normalized address: a retry sends the batch again with the same keys and bodies,
and the provider answers the emails already accepted without sending them twice (24 h window).
`raw_leads` is only written at the end of the batch, so a retry restarts from the same `index`.

Failure modes:
    - Functional (no retry): invalid payload; file refused by Drive or not a valid CSV; email
      sender misconfigured (`EmailConfigError`: a missing setting, a rejected key or sender), which
      stops the batch. The file is marked `failed` (`index` unchanged), so that it can be
      corrected and launched again.
    - Transient (any other error: Drive, Firestore, provider outage, rate limit, timeout, a failed
      write of `failed` included): 3 attempts.
    - Exhausted: returns None, the file stays `running` at the same `index` and the message is
      redelivered.

Nothing from the CSV (addresses included) nor any email token or body is logged, returned or
put in an error, except counts.
"""

import asyncio
import csv
import io
import logging
from datetime import UTC, datetime
from typing import Any

import backoff
from pydantic import ValidationError

from ..core.config import get_settings
from ..email import (
    EmailConfigError,
    EmailRefusedError,
    build_invitation,
    get_email_sender,
    idempotency_key,
    normalize_address,
)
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

BATCH_SIZE = 50
# Separators that never appear in a usable address (often several addresses in one cell).
# Whitespace of any kind is refused separately, with str.isspace.
FORBIDDEN_ADDRESS_CHARACTERS = frozenset(",;/")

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
    """Email the next batch of a running file (see the module docstring)."""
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

    first = raw_leads.index
    batch = leads[first - 1 : first - 1 + BATCH_SIZE]
    interval = get_settings().email_send_interval_seconds
    sent = 0
    called = False
    try:
        for lead in batch:
            address = normalize_address(lead["email"] or "")
            if not _is_valid_address(address):
                continue
            if called:
                await asyncio.sleep(interval)  # Stays under the provider's rate limit.
            called = True
            sent += await _send_invitation(address)
    except EmailConfigError as e:
        refusal = e
    if refusal is not None:
        await _mark_failed(raw_leads)
        return _failed(job, type(refusal).__name__, str(refusal))

    next_index = first + len(batch)
    await _save_progress(raw_leads, next_index, completed=next_index > len(leads))
    await _mark_done(job)
    not_sent = len(batch) - sent
    logger.info("Job done", extra=_log_fields(job) | {"sent": sent, "not_sent": not_sent})
    return ApiResponse(data={"file_id": file_id, "sent": sent, "not_sent": not_sent})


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


def _is_valid_address(address: str) -> bool:
    """Simple check of a normalized (trimmed, lower-cased) address.

    Valid when it has exactly one `@`, no whitespace of any kind, none of `,`, `;`, `/`, at least
    one character before the `@`, and a domain holding a `.` that neither starts nor ends with
    `.`. An empty address is invalid. This is not a full RFC 5322 check: it only keeps obviously
    malformed cells from reaching the email provider.
    """
    if address.count("@") != 1:
        return False
    if any(c.isspace() or c in FORBIDDEN_ADDRESS_CHARACTERS for c in address):
        return False
    local, domain = address.split("@")
    return bool(local) and "." in domain and not domain.startswith(".") and not domain.endswith(".")


async def _send_invitation(address: str) -> bool:
    """Send the invitation to a normalized, valid address; return whether it was accepted.

    Raises:
        EmailConfigError: If the sender is misconfigured (the batch stops).
    """
    invitation = build_invitation(address)
    try:
        await get_email_sender().send(
            to=address,
            subject=invitation.subject,
            html=invitation.html,
            idempotency_key=idempotency_key(address),
        )
    except EmailRefusedError:
        return False
    return True


async def _save_progress(raw_leads: RawLeads, index: int, *, completed: bool) -> None:
    """Store the first row not processed, the status and `updated_at` only."""
    status = RawLeadsStatus.COMPLETED if completed else RawLeadsStatus.RUNNING
    progress = raw_leads.model_copy(
        update={"index": index, "status": status, "updated_at": datetime.now(UTC)}
    )
    await get_async_firestore_client().update_document(
        Collection.RAW_LEADS,
        raw_leads.file_id,
        progress.model_dump(mode="json", include={"index", "status", "updated_at"}),
    )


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
