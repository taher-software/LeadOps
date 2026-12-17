"""
Job `prospect_leads`: email the Azibodin invitation to the next batch of a leads file.

Trigger: `POST /leads/prospection` publishes it to Pub/Sub (launch, relaunch); each batch that
leaves rows enqueues the next one through Cloud Tasks (`POST /cloud_task`, step 8).

Day: the calendar day in Africa/Tunis (UTC+1, no daylight saving), read from `app.core.clock.now`.
Working day: Monday to Friday, no holidays.

Payload: `ProspectLeadsPayload {file_id}`.

Lease (one prospection job at a time, all files): before anything else (the completion marker
included), the job takes the lease `leases/prospection` (`Lease {holder: job_id, expires_at,
created_at, updated_at}`), valid `PROSPECTION_LEASE_SECONDS` (default 900 s, longer than the
longest delivery). Taking it is one Firestore transaction: it is taken when absent or expired
(a lease left by a crashed job is taken over), refused while another delivery holds it, even one
of the same message (same `job_id`). Refused: a transient error (`LeaseBusy`), retried like any
other, then answered 503 so that the broker delivers the message again later (logged at INFO,
"Lease busy", not as an error). Each attempt that took it releases it at its end, whatever the
outcome (success, functional failure, an error that goes to a retry or exhausts the attempts):
the document is deleted only if this job still holds it. A failure to release is logged and changes nothing else; the lease then expires on its own.

Behavior (under the lease):
    1. A redelivered message whose marker `job_runs/{job_id}` is done (its email search
       checkpoints are cleared again), or a message for a file whose `raw_leads/{file_id}` is not
       `running`, is answered `data {file_id}`, nothing else done.
       Daily cap reached (`batch_date` is today and `rows_today` >= 50), or a non-working day
       (Saturday, Sunday: every delivery, a launch included, waits for Monday 09:00): nothing is
       read, sent or written to `raw_leads`; the next batch is enqueued (step 8, same task id: no
       second task), the marker stored, and the answer is `data {file_id, sent: 0, not_sent: 0}`.
    2. Downloads the CSV from Drive and reads it (UTF-8, BOM accepted, comma separated, `email`
       and `denomination` columns required). Row 1 is the first data row.
    3. Reads the track file `track_prospection.csv` (see `track_file`), searched by name, not
       trashed, in the Drive folder `DRIVE_FOLDER_ID`, else the root of My Drive: none yet, the
       track starts empty; one, the account must be able to edit it (`capabilities/canEdit`),
       then it is downloaded and parsed strictly; two or more, the file is stopped (name
       conflict). Nothing is emailed before the track file is read.
    4. Batch: from row `index` (`index` of `raw_leads`), at most 50 rows, and at most
       `50 - rows_today` when `batch_date` is today (daily cap: 50 rows per file per day). Every
       row of the batch counts in the 50, whether an email is sent or not.
    4b. Email search, before any email of the batch: each row whose `email` is empty after
       trimming and whose `denomination` is not is searched by the `find_email` agent (AI web
       search, address kept only when written on the page it cites), with its 1-based row
       number in the file. At most MAX_CONCURRENT_SEARCHES (10) searches run at the same time,
       so that up to 50 fit the push deadline and the lease. A found address becomes the row's
       address for step 5 and is written in the `email` column of its track row (the only source
       value the job changes); no address found: not sent, `email` left empty. A row with a
       filled `email` (valid or not), or with neither `email` nor `denomination`, is not
       searched. Each search is checkpointed (`llm_checkpoints/{job_id}:{row}`), so a retry of
       the job pays no search twice; the checkpoints are cleared after the completion marker on
       every successful exit (step 9, daily cap, non-working day, marker already found), never
       on a failed one.
       A failed search never stops the job, the batch or the file: that lead has no address (not
       sent, tracked with `email` empty, counted in the 50, never searched again once `index`
       moves on) and the batch goes on in the same delivery. OpenAI outage (rate limit, 5xx,
       timeout, connection), once the OpenAI client's own retries are spent
       (`find_email.SearchFailed`): the other searches go on; it is not checkpointed. Invalid
       output after one correction: no address, checkpointed by the agent. Search refused by
       OpenAI or OpenAI not configured (`find_email.SearchRefused`: wrong key, no credit left,
       model unset): the searches still waiting for a slot are not started (the running ones
       end), and one admin alert `AI_CONFIG` (naming OpenAI) is sent for that delivery attempt;
       a failed alert is logged only. A batch with no lead to search never needs the OpenAI
       settings. Any other error of a search (Firestore on a checkpoint, a bug) is not an AI
       failure: see the transient failure modes.
    5. Each row, in order: the address is trimmed and lower-cased; an empty or invalid one (not
       exactly one `@`, any whitespace (tab and non-breaking space included), `,`, `;` or `/`,
       nothing before the `@`, no `.` in the domain, or a domain starting or ending with `.`) is
       not sent. An address already emailed is not sent either: the normalized `email` of a track
       row whose `sent` is `yes` (any case, surrounding spaces allowed), from any leads file, or
       an address accepted earlier in this batch. Otherwise the invitation is sent with the idempotency key of the address; an
       address refused by the provider is not sent and the next row goes on. Two consecutive
       send calls are spaced by `EMAIL_SEND_INTERVAL_SECONDS` (default 0.6 s; none before the
       first call, none for a row skipped without calling the provider): Resend allows about 2
       requests per second by default, and a rate-limit answer is a transient error that
       restarts the batch from its first row. Every row of the batch, sent or not, gives a track
       row (`sent` = `yes` when the provider accepted the email, empty otherwise).
       Early stop: when the batch stops on a row (sender misconfigured, or any other error such
       as a provider outage), the rows processed before it are merged and written to the track
       file as in step 6, then the stop goes on (see the failure modes): failed, or a retry of
       the attempt. The rows after it are not written. A failure of that write is logged and does
       not change the stop.
    6. Writes the track file: the rows already in it, kept as they are (manual edits included),
       merged with the rows of the batch; the existing file is updated in place, or a new one is
       created in the folder of step 3.
    7. `raw_leads`, in one update: `index` = first row not processed, `batch_date` = today,
       `rows_today` = rows processed today (this batch included), `updated_at`; `completed` when
       no row is left (a header-only file included), otherwise still `running`.
    8. File still `running`: enqueues the next batch on Cloud Tasks, a new `prospect_leads` job
       (same payload, new `job_id`) posted to `/cloud_task` at 09:00 in Tunis on the next working
       day (Friday, Saturday, Sunday: Monday), task id `prospect-{file_id}-{YYYY-MM-DD}` of that
       day. A completed or failed file enqueues nothing; a relaunch restarts the chain.
    9. Stores the completion marker, clears the email search checkpoints, and answers `data {file_id, sent, not_sent}`, `not_sent` being
       the rows of the batch with no accepted email.
    Marking a file `failed` (functional failures below) reads `raw_leads` again first and writes
    only if the file is still `running`: a stale read never overwrites another status.

Idempotency: the job key is `job_id` (completion marker, checked first under the lease, so two
deliveries of one message never run at the same time). The email key is the
sha256 of the normalized address: a retry sends the batch again with the same keys and bodies,
and the provider answers the emails already accepted without sending them twice (24 h window).
`raw_leads` is only written at the end of the batch, so a retry restarts from the same `index`.
Once written, the daily cap holds: a retry or a redelivery of the same day (enqueue failed, marker
lost) finds `rows_today` at 50 and sends nothing; it only enqueues again. The next batch's task id
is the file and the scheduled day: Cloud Tasks keeps one task per id (an id already taken is
answered as already enqueued), so retries, redeliveries and a same-day relaunch make one chain.
The track file is written before `raw_leads`, and also when the batch stops early: a retry, a
redelivery or a relaunch reads it back, emails no address marked sent there, and the merge does
not append a row already there (same expected fields), so each lead is written once and each
address emailed once. Each attempt that stops during the sends writes the track file first (at
most 3 Drive writes per failed delivery), so the next attempt does not request again the
addresses already accepted.

Failure modes:
    - Functional (no retry): invalid payload; file refused by Drive or not a valid CSV; track file
      unreadable (refused by Drive, empty, not UTF-8, a malformed CSV such as an unclosed quote,
      no `email` or `sent` column), not editable by the Drive account (`canEdit` false), or in
      conflict (several files with its name), all found before any email and leaving every
      track file untouched; email sender misconfigured (`EmailConfigError`: a missing setting, a
      rejected key or sender), which stops the batch (the rows before it are tracked); the final
      write of the track file refused
      by Drive with a 403 (read-only file, storage full), after the batch was sent: its emails
      are not tracked, and a relaunch sends them again with the same keys (not delivered twice
      within the provider's 24 h window). The file is marked `failed` (`index` unchanged), so
      that it can be corrected and launched again, then an alert is emailed to `ADMIN_EMAIL`
      (`send_admin_alert`: never raises, logged only when the setting is unset or the send fails;
      idempotency key from `job_id`).
    - Transient (any other error: the lease held by another delivery, Drive, a track file update answered 404 included, Firestore,
      provider outage, rate limit, timeout, a failed write of `failed` included, the enqueue of
      the next batch refused by Cloud Tasks): 3 attempts. An enqueue failure comes after
      `raw_leads` is written: the attempts that follow hit the daily cap and only enqueue.
    - An AI search failure never fails the job (step 4b). Any other error of a search
      (Firestore on a checkpoint, a bug) is raised once every running search has ended (those
      still waiting for a slot are not started), before any email; the searches done are
      checkpointed and skipped by the retry. A failure to clear the checkpoints after the marker
      is transient: the retry finds the marker and clears them.
    - Transient during the sends: the rows processed before the failing one are written to the
      track file, then the error is raised again for the retry (those rows are not emailed
      again).
    - Exhausted: returns None and the message is redelivered; the file stays `running` (at the
      same `index`, unless only the enqueue failed: then the redelivery enqueues without sending).
      The lease is released by each attempt, so the redelivery or another file is not blocked.

Nothing from the CSV (addresses included), no found address or source page, nor any email token
or body is logged, returned or put in an error, except counts (rows searched, addresses kept).
"""

import asyncio
import csv
import io
import logging
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import backoff
from pydantic import ValidationError

from ..core.clock import now
from ..core.config import get_settings
from ..email import (
    AlertReason,
    EmailConfigError,
    EmailRefusedError,
    build_invitation,
    get_email_sender,
    idempotency_key,
    is_valid_address,
    normalize_address,
    send_admin_alert,
)
from ..gcp import (
    AlreadyExists,
    DriveFileError,
    get_async_cloud_tasks_client,
    get_async_drive_client,
    get_async_firestore_client,
)
from ..globals.enum import Collection, JobType, Status
from ..globals.error import Error, FunctionalJobError
from ..globals.job_message import JobMessage
from ..globals.job_run import JobRun, JobRunStatus
from ..globals.lease import Lease
from ..globals.raw_leads import RawLeads, RawLeadsStatus
from ..globals.response import ApiResponse
from .agents import find_email
from .agents.find_email import FindEmailInput
from .payloads import ProspectLeadsPayload
from .track_file import (
    TRACK_FILE_NAME,
    TRACK_MIME_TYPE,
    TrackFileConflict,
    TrackFileNotWritable,
    TrackFileUnreadable,
    TrackRow,
    is_sent,
    merge,
    parse,
    track_row,
    write,
)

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
# Rows of one file processed per calendar day in Tunis, sent or not.
DAILY_CAP = 50
# The day of the prospection: Africa/Tunis (UTC+1, no daylight saving).
TUNIS = ZoneInfo("Africa/Tunis")
# Local time, in Tunis, at which the next batch of a file is delivered.
NEXT_BATCH_TIME = time(9, 0)
# Working days: Monday (0) to Friday (4), no holidays.
LAST_WORKING_WEEKDAY = 4
# Document id of the lease in `leases`: one prospection job at a time, all files.
LEASE_ID = "prospection"
# Email searches of one batch running at the same time (web searches of up to 50 rows must fit
# the push deadline and the lease).
MAX_CONCURRENT_SEARCHES = 10

# Alert reason of a failure found while reading the track file.
_ALERT_REASONS: dict[type[FunctionalJobError], AlertReason] = {
    TrackFileUnreadable: AlertReason.TRACK_FILE_UNREADABLE,
    TrackFileConflict: AlertReason.TRACK_FILE_CONFLICT,
    TrackFileNotWritable: AlertReason.TRACK_FILE_NOT_WRITABLE,
}

# Message of a track file that Drive refuses to show or to download.
_TRACK_REFUSED = (
    "Drive refused the track file: it is not visible, access is denied, a quota is reached, or "
    "it is not a downloadable file (such as a Google Sheet)"
)

# One row of the CSV: every column of COLUMNS, None when the file does not have it.
type Lead = dict[str, str | None]


class LeaseBusy(Exception):
    """Another prospection job holds the lease: transient, retried, then redelivered (503)."""


def _log_giveup(details: Any) -> None:
    job: JobMessage = details["args"][0]
    if isinstance(details["exception"], LeaseBusy):
        # Expected while another file runs: not an error, the broker delivers it again later.
        logger.info("Lease busy, the message will be redelivered", extra=_log_fields(job))
        return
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

    await _acquire_lease(job)
    try:
        return await _prospect(job, file_id)
    finally:
        await _release_lease(job)


async def _prospect(job: JobMessage, file_id: str) -> ApiResponse:
    """Steps 1 to 9 of the module docstring, run while the job holds the lease."""
    if await _is_done(job):
        await find_email.clear(job.job_id)
        logger.info("Job ignored: already done", extra=_log_fields(job))
        return ApiResponse(data={"file_id": file_id})
    raw_leads = await _get_raw_leads(file_id)
    if raw_leads.status != RawLeadsStatus.RUNNING:
        logger.info("Job ignored: file not running", extra=_log_fields(job))
        return ApiResponse(data={"file_id": file_id})

    today = now().astimezone(TUNIS).date()
    rows_today = _rows_processed_on(raw_leads, today)
    if rows_today >= DAILY_CAP or not _is_working_day(today):
        await _enqueue_next_batch(file_id, today)
        await _mark_done(job)
        await find_email.clear(job.job_id)
        logger.info("Daily cap reached or non-working day, nothing sent", extra=_log_fields(job))
        return ApiResponse(data={"file_id": file_id, "sent": 0, "not_sent": 0})

    refusal: FunctionalJobError | None = None
    leads: list[Lead] = []
    try:
        leads = _read_leads(await _download(file_id))
    except FunctionalJobError as e:
        refusal = e
    if refusal is not None:
        return await _stop(job, raw_leads, refusal, AlertReason.SOURCE_FILE_REFUSED)

    track_id: str | None = None
    track_rows: list[TrackRow] = []
    try:
        track_id, track_rows = await _read_track()
    except FunctionalJobError as e:
        refusal = e
    if refusal is not None:
        return await _stop(job, raw_leads, refusal, _ALERT_REASONS[type(refusal)])

    first = raw_leads.index
    batch = leads[first - 1 : first - 1 + min(BATCH_SIZE, DAILY_CAP - rows_today)]
    found = await _search_missing_emails(job, batch, first, file_id)

    interval = get_settings().email_send_interval_seconds
    emailed = _already_emailed(track_rows)
    sent = 0
    called = False
    new_rows: list[TrackRow] = []
    try:
        for position, lead in enumerate(batch):
            if position in found:
                lead = {**lead, "email": found[position]}
            address = normalize_address(lead["email"] or "")
            accepted = False
            if is_valid_address(address) and address not in emailed:
                if called:
                    await asyncio.sleep(interval)  # Stays under the provider's rate limit.
                called = True
                accepted = await _send_invitation(address)
            if accepted:
                emailed.add(address)
            sent += int(accepted)
            new_rows.append(track_row(lead, sent=accepted))
    except EmailConfigError as e:
        refusal = e
    except Exception:
        # Track what was accepted, then re-raise: backoff retries as before.
        await _write_track_on_stop(job, track_id, merge(track_rows, new_rows))
        raise
    if refusal is not None:
        await _write_track_on_stop(job, track_id, merge(track_rows, new_rows))
        return await _stop(job, raw_leads, refusal, AlertReason.SENDER_CONFIG)

    try:
        await _write_track(track_id, merge(track_rows, new_rows))
    except TrackFileNotWritable as e:
        refusal = e
    if refusal is not None:
        return await _stop(job, raw_leads, refusal, AlertReason.TRACK_FILE_NOT_WRITABLE)

    next_index = first + len(batch)
    completed = next_index > len(leads)
    await _save_progress(
        raw_leads, next_index, completed=completed, day=today, rows_today=rows_today + len(batch)
    )
    if not completed:
        await _enqueue_next_batch(file_id, today)
    await _mark_done(job)
    await find_email.clear(job.job_id)
    not_sent = len(batch) - sent
    logger.info("Job done", extra=_log_fields(job) | {"sent": sent, "not_sent": not_sent})
    return ApiResponse(data={"file_id": file_id, "sent": sent, "not_sent": not_sent})


def _needs_search(lead: Lead) -> bool:
    """An empty `email` cell (after trimming) and a company name: the address is searched."""
    return not (lead["email"] or "").strip() and bool((lead["denomination"] or "").strip())


async def _search_missing_emails(
    job: JobMessage, batch: list[Lead], first: int, file_id: str
) -> dict[int, str]:
    """Search the address of every lead of the batch that needs one, before any email is sent.

    At most MAX_CONCURRENT_SEARCHES searches run at the same time, started in file order. Each
    lead is searched with its 1-based row number in the file (`first` + its position), the key of
    its checkpoint, so a retried job pays no search twice.

    A failed AI search never raises: that lead has no address and the batch goes on.
    - `find_email.SearchRefused` (refused by OpenAI, or OpenAI not configured): the searches
      still waiting for a slot are not started (they would fail the same way), the running ones
      end, and one admin alert `AlertReason.AI_CONFIG` is sent (never raises).
    - `find_email.SearchFailed` (OpenAI outage after the client's own retries, timeout,
      connection): the other searches go on.

    Args:
        job: The running job (its id keys the checkpoints and the alert).
        batch: The leads of the batch, in file order.
        first: Row number of the first lead of the batch.
        file_id: The leads file, named in the alert.

    Returns:
        The verified address found, by position in the batch; leads with none are left out.

    Raises:
        Exception: Any other error of a search (Firestore on a checkpoint, a bug), once every
            running search has ended (their checkpoints are kept), the searches still waiting
            being skipped; with several, the one of the first lead in file order. Transient for
            the job: its backoff retries it.
    """
    positions = [position for position, lead in enumerate(batch) if _needs_search(lead)]
    if not positions:
        return {}
    limit = asyncio.Semaphore(MAX_CONCURRENT_SEARCHES)
    refusal: find_email.SearchRefused | None = None
    crashed = False
    failed = 0

    async def search(position: int) -> str | None:
        nonlocal refusal, crashed, failed
        lead = batch[position]
        data = FindEmailInput(
            row=first + position,
            company=lead["denomination"] or "",
            activity=lead["activite"],
            region=lead["gouvernorat"],
            website=lead["url"],
            contact=lead["responsable"],
        )
        async with limit:
            if refusal is not None or crashed:
                return None  # Not started: OpenAI refuses the searches, or the job will fail.
            try:
                return (await find_email.run(job.job_id, data)).email
            except find_email.SearchRefused as e:
                # Set before the slot is released to a waiting search.
                refusal = refusal or e
            except find_email.SearchFailed as e:
                logger.warning(
                    "Email search failed, the lead gets no address",
                    extra=_log_fields(job) | {"error_type": type(e).__name__},
                )
            except BaseException:
                crashed = True  # Set before the slot is released to a waiting search.
                raise
            failed += 1
            return None

    # Created in file order: the semaphore hands its slots out in that order.
    results = await asyncio.gather(
        *(search(position) for position in positions), return_exceptions=True
    )
    errors = [result for result in results if isinstance(result, BaseException)]
    if errors:
        raise errors[0]
    found = {
        position: address
        for position, address in zip(positions, results, strict=True)
        if isinstance(address, str)
    }
    logger.info(
        "Email searches done",
        extra=_log_fields(job)
        | {"searched": len(positions), "kept": len(found), "failed": failed},
    )
    if refusal is not None:
        logger.warning(
            "Email searches refused by OpenAI, the waiting ones skipped",
            extra=_log_fields(job) | {"error_type": type(refusal).__name__},
        )
        await send_admin_alert(
            file_id=file_id, reason=AlertReason.AI_CONFIG, job_id=job.job_id, detail=str(refusal)
        )
    return found


async def _acquire_lease(job: JobMessage) -> None:
    """Take the lease `leases/prospection` for this job, until now + PROSPECTION_LEASE_SECONDS.

    Raises:
        LeaseBusy: If another job holds it and it has not expired (transient: retried).
    """
    moment = now()
    seconds = get_settings().prospection_lease_seconds
    lease = Lease(
        holder=job.job_id,
        expires_at=moment + timedelta(seconds=seconds),
        created_at=moment,
        updated_at=moment,
    )
    acquired = await get_async_firestore_client().acquire_lease(
        Collection.LEASES, LEASE_ID, lease.model_dump(mode="json"), now=moment
    )
    if not acquired:
        logger.info("Lease held by another job, attempt deferred", extra=_log_fields(job))
        raise LeaseBusy("Another prospection job holds the lease")


async def _release_lease(job: JobMessage) -> None:
    """Release the lease if this job still holds it; a failure is logged, never raised.

    The outcome of the attempt (answer, error for a retry) goes on whatever happens here: a lease
    that is not released expires after PROSPECTION_LEASE_SECONDS.
    """
    try:
        await get_async_firestore_client().release_lease(
            Collection.LEASES, LEASE_ID, holder=job.job_id
        )
    except Exception as e:  # noqa: BLE001 - the attempt's outcome must go on; the lease expires.
        logger.error(
            "Lease not released, it expires on its own",
            extra=_log_fields(job) | {"error_type": type(e).__name__},
        )


async def _is_done(job: JobMessage) -> bool:
    document = await get_async_firestore_client().get_document(Collection.JOB_RUNS, job.job_id)
    return document is not None and JobRun.model_validate(document).status == JobRunStatus.DONE


async def _get_raw_leads(file_id: str) -> RawLeads:
    document = await get_async_firestore_client().get_document(Collection.RAW_LEADS, file_id)
    return RawLeads.model_validate(document)


def _rows_processed_on(raw_leads: RawLeads, day: date) -> int:
    """Rows of the file already processed on `day` (0 when its last batch was another day)."""
    if raw_leads.batch_date != day.isoformat():
        return 0
    return raw_leads.rows_today or 0


def _is_working_day(day: date) -> bool:
    """Monday to Friday (no holidays)."""
    return day.weekday() <= LAST_WORKING_WEEKDAY


def _next_working_day(day: date) -> date:
    """The first Monday to Friday after `day` (Friday, Saturday and Sunday give Monday)."""
    following = day + timedelta(days=1)
    while not _is_working_day(following):
        following += timedelta(days=1)
    return following


async def _enqueue_next_batch(file_id: str, today: date) -> None:
    """Enqueue the job of the next batch, next working day at 09:00 in Tunis.

    The task id holds the file and the scheduled day: Cloud Tasks keeps one task per id, and the
    wrapper answers an id already taken as already enqueued, so every call of the same day leaves
    one task. Any other error propagates (transient, retried).
    """
    day = _next_working_day(today)
    successor = JobMessage(
        job_type=JobType.PROSPECT_LEADS,
        created_at=now(),
        payload=ProspectLeadsPayload(file_id=file_id).model_dump(mode="json"),
    )
    await get_async_cloud_tasks_client().create_task(
        successor,
        task_id=f"prospect-{file_id}-{day.isoformat()}",
        schedule_time=datetime.combine(day, NEXT_BATCH_TIME, tzinfo=TUNIS).astimezone(UTC),
    )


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


async def _read_track() -> tuple[str | None, list[TrackRow]]:
    """Find and read the track file in the configured Drive folder (else the root).

    Returns:
        The track file id and its rows; (None, []) when there is none yet.

    Raises:
        TrackFileConflict: If several files bear its name (none of them is read).
        TrackFileNotWritable: If the Drive account cannot edit it.
        TrackFileUnreadable: If Drive refuses its capabilities or its download, or it cannot be
            parsed.
    """
    drive = get_async_drive_client()
    found = await drive.find_files(TRACK_FILE_NAME)
    if len(found) > 1:
        raise TrackFileConflict(len(found))
    if not found:
        return None, []
    try:
        can_edit = await drive.can_edit(found[0])
    except DriveFileError:
        raise TrackFileUnreadable(_TRACK_REFUSED) from None
    if not can_edit:
        raise TrackFileNotWritable(
            "The Drive account cannot edit the track file: it is shared with it as read-only. "
            "Give it edit rights"
        )
    try:
        content = await drive.download(found[0])
    except DriveFileError:
        raise TrackFileUnreadable(_TRACK_REFUSED) from None
    return found[0], parse(content)


def _already_emailed(rows: list[TrackRow]) -> set[str]:
    """Normalized addresses of the track rows marked sent (`yes`, any case, spaces allowed)."""
    return {normalize_address(row["email"]) for row in rows if is_sent(row)}


async def _write_track_on_stop(job: JobMessage, track_id: str | None, rows: list[TrackRow]) -> None:
    """Write the track file when the batch stops early; a failure is logged, never raised.

    The stop itself (failed and alert, or redelivery) goes on whatever happens here.
    """
    try:
        await _write_track(track_id, rows)
    except Exception as e:  # noqa: BLE001 - the stop must go on; nothing is retried here.
        logger.error(
            "Track file not written on early stop",
            extra=_log_fields(job) | {"error_type": type(e).__name__},
        )


async def _write_track(track_id: str | None, rows: list[TrackRow]) -> None:
    """Replace the content of the track file, or create it in the configured folder.

    Raises:
        TrackFileNotWritable: If Drive answers 403 (no edit right, storage full). A 404 on the
            update (file deleted meanwhile) stays a transient `DriveFileError`: the retry
            searches again.
    """
    content = write(rows)
    drive = get_async_drive_client()
    try:
        if track_id is None:
            await drive.upload(content, TRACK_FILE_NAME, mime_type=TRACK_MIME_TYPE)
        else:
            await drive.update(track_id, content, TRACK_MIME_TYPE)
    except DriveFileError as e:
        if e.status_code != 403:
            raise
        raise TrackFileNotWritable(
            "Drive refused to write the track file after the batch was sent (no edit right, or "
            "storage full): the emails of this batch are not tracked"
        ) from None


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


async def _save_progress(
    raw_leads: RawLeads, index: int, *, completed: bool, day: date, rows_today: int
) -> None:
    """Store, in one update, the first row not processed, the status, the day and its rows
    processed (daily cap), and `updated_at` only.
    """
    status = RawLeadsStatus.COMPLETED if completed else RawLeadsStatus.RUNNING
    progress = RawLeads.model_validate(
        raw_leads.model_dump()
        | {
            "index": index,
            "status": status,
            "batch_date": day.isoformat(),
            "rows_today": rows_today,
            "updated_at": now(),
        }
    )
    await get_async_firestore_client().update_document(
        Collection.RAW_LEADS,
        raw_leads.file_id,
        progress.model_dump(
            mode="json", include={"index", "status", "batch_date", "rows_today", "updated_at"}
        ),
    )


async def _mark_failed(job: JobMessage, raw_leads: RawLeads) -> None:
    """Change the status and `updated_at` only, if the file is still `running`.

    The document is read again first: the value read at the start of the job may be stale, and
    `failed` must never overwrite a file that is no longer running.
    """
    document = await get_async_firestore_client().get_document(
        Collection.RAW_LEADS, raw_leads.file_id
    )
    current = None if document is None else RawLeads.model_validate(document)
    if current is None or current.status != RawLeadsStatus.RUNNING:
        logger.warning("File no longer running, not marked failed", extra=_log_fields(job))
        return
    failed = current.model_copy(
        update={"status": RawLeadsStatus.FAILED, "updated_at": now()}
    )
    await get_async_firestore_client().update_document(
        Collection.RAW_LEADS,
        raw_leads.file_id,
        failed.model_dump(mode="json", include={"status", "updated_at"}),
    )


async def _mark_done(job: JobMessage) -> None:
    moment = now()
    run = JobRun(
        job_type=job.job_type, status=JobRunStatus.DONE, created_at=moment, updated_at=moment
    )
    try:
        await get_async_firestore_client().create_document(
            Collection.JOB_RUNS, run.model_dump(mode="json"), document_id=job.job_id
        )
    except AlreadyExists:
        pass  # Stored by a duplicate delivery running at the same time.


async def _stop(
    job: JobMessage, raw_leads: RawLeads, error: FunctionalJobError, reason: AlertReason
) -> ApiResponse:
    """Mark the file failed, alert the admin (never raises), answer FAILED without retry."""
    await _mark_failed(job, raw_leads)
    await send_admin_alert(
        file_id=raw_leads.file_id, reason=reason, job_id=job.job_id, detail=str(error)
    )
    return _failed(job, type(error).__name__, str(error))


def _failed(job: JobMessage, error_type: str, message: str) -> ApiResponse:
    logger.warning("Job failed, no retry", extra=_log_fields(job) | {"error_type": error_type})
    return ApiResponse(status=Status.FAILED, error=Error(type=error_type, message=message))


def _log_fields(job: JobMessage) -> dict[str, Any]:
    return {"job_id": job.job_id, "job_type": job.job_type.value}
