# leads-prospection

Source: Notion page "Automated Leads Prospection". First attempt archived on the local branch
`archive/leads-prospection-v1` (code and tests not to be continued; its fakes may be reused).

## Goal

From the `file_id` of a CSV on Google Drive, email the Azibodin invitation to 50 leads per working
day until the end of the file, keep `track_prospection.csv` up to date on Drive, and never email
the same address twice.

## Slices

| slice | what can be checked at its end | depends_on |
|---|---|---|
| 1 launch | POST publishes one job; a second call for the same file gets 409 | - |
| 2a receive | a message reaches the worker route, the job runs and reads the CSV; a bad message or file is refused | 1 |
| 2b send | the first 50 leads get the Azibodin email; refusals, bad configuration and outages are handled | 2a |
| 3 track | the track file is on Drive; an address never gets two emails | 2b |
| 4 continue | next working day, one job at a time, resume after a failure, relaunch rules | 3 |
| 5 find email | the AI finds the missing addresses | 4 |

No real sending before the end of slice 4.

## Estimate

2026-11-30: about 13 h (agents: 5 h, developer reviews: 8 h). Not counted: production deployment
and GCP setup.

2026-12-01, at gate.code of slice 1: about 12 h (agents: 4.5 h, developer reviews: 7.5 h).

2026-12-01, slice 2 split into 2a and 2b: about 13.5 h (agents: 5.5 h, developer reviews: 8 h).

2026-12-01, at gate.code of slice 2a (before its corrections): about 11.5 h (agents: 4 h,
developer reviews: 7.5 h).

## Contract, slice 1

`POST /leads/prospection`, body `ProspectionStart {file_id: non-empty, ^[A-Za-z0-9_-]+$}`.

- Not launched yet: creates `raw_leads/{file_id}` (status `running`), then publishes one
  `JobMessage` to Pub/Sub with job type `prospect_leads` and payload `{file_id}`. Answers 202,
  `data {file_id, job_id}`, where job_id is the id of the published job.
- Already launched (`running` or `completed`): 409, nothing published.
- Publish fails: 500, and the file is marked `failed` so that it can be launched again at once.
- `failed`: launched again, 202.
- Invalid body: 422, nothing stored or published.

The endpoint never opens the file, calls Drive or sends email. Stored document: `RawLeads
{file_id, index, status, created_at, updated_at}`, index 1 at the first launch, kept on a relaunch.

## Triage

- A: none open for this slice.
- B: the five bullets above, plus "two files are independent".
- C (neither built nor tested): two simultaneous relaunches of a failed file; document deleted or
  corrupted by hand; Firestore outage details; age of a running launch (slice 4).

## Units, slice 1

| id | owner | files | depends_on | acceptance |
|---|---|---|---|---|
| test.launch | test | tests/acceptance/test_leads_prospection_launch.py, tests/conftest.py, tests/fakes, pytest.ini, requirements.txt (test lines) | - | red for the right reason, twice |
| gate.tests | HUMAN | - | test.launch needs | explicit validation |
| async.payload | async | globals/enum/job_type.py, globals/enum/collection.py, globals/enum/__init__.py, async_jobs/payloads/__init__.py, async_jobs/payloads/prospect_leads.py (ProspectLeadsPayload {file_id}) | gate.tests gates | imports work |
| api.launch | api | routers/leads/**, globals/raw_leads.py (RawLeads, RawLeadsStatus; the job will share them) | async.payload needs | all but the publish |
| async.publish | async | routers/leads/services.py | api.launch needs | publish written; slice tests green after the mount |
| orchestrator.mount | orchestrator | main.py, routers/health/__init__.py (relative imports, include_router) | async.publish needs | app starts |
| review.crosscut | review | .claude/reviews/leads-prospection.md | build units observes | report written |
| gate.code | HUMAN | - | - | explicit validation |

gate.tests (slice 1): **open**. Validated explicitly by the developer on 2026-11-30T19:58:34+01:00
("ok c'est clair, implémente"), with both choices: on a relaunch `created_at` is kept and
`updated_at` changes; every launch publishes a new `job_id`, which is never stored in raw_leads.
Frozen sha256 of the acceptance file:
7d16b63bfa2c5805c760e7d6206a3f93b61233d5d34b9237d2a2a66d9461a4e4
Frozen at validation: the acceptance file. conftest.py and fakes.py may only be extended, by
test-agent, in later slices. All slice tests run after orchestrator.mount, which closes the slice.

## Decisions

Kept from the first attempt, applied in the slice they concern:
- Launch is manual, in normal hours; no guard against theoretical weekend or midnight launches.
- 50 rows per working day and per file, Monday to Friday, 09:00 Africa/Tunis, no holidays.
- A file is launched once (409); relaunch when failed, or running without progress for 4 days.
- One job at a time: an expiring Firestore lease; a busy job is answered 503 and redelivered.
- Track file checked before each send; claims in Firestore, cleaned after a successful upload; an
  unresolved send of 23 h or more is never sent again. No second download of the track file.
- The source CSV provides only the expected fields; any other column, `sent` included, is ignored.
  `track_prospection.csv` is the only source of truth for `sent`, `interested`, `validated`
  (developer, 2026-12-01; replaces the former refusal of those columns). Expected: ident,
  denomination, activite, telephone, gouvernorat, responsable, email, telephone_detail, url.
  Only `email` and `denomination` are required columns.
- The track file always has every expected field plus the three tracking columns, with empty
  values for the missing ones, as Notion asks. Confirmed by the developer ("je
  garde ma règle", 2026-12-01): a column outside the list never appears in the track file, even
  though Notion says "all the columns of the source file".
- An unknown file fails for good. Sender configuration errors stop the batch, recognised by name in 400 as in 422.
- AI address kept only if the exact address is on its source page; AI temporary data cleared at
  each successful end. No connection pinning to the checked IP.
- Lead answers are out of scope. Relative imports; `uvicorn app.main:app --app-dir src`.
- Approved dependencies: backoff 2.2.1, httpx 0.29.0, itsdangerous 2.2.0, openai 3.60.0, resend
  2.56.2, pytest 9.2.0, pytest-asyncio 1.5.0, pytest-mock 3.17.0, factory-boy 3.3.3, Faker 40.63.0.
- Open, to settle in their slice: F1 (a long outage leaves the file running), F2
  (`missing_required_fields` as a configuration error). Both were proposed, neither answered.

## Slice 1, corrections accepted at gate.code (2026-12-01)

gate.code (slice 1): **open**. Code and tests 7 to 9 validated by the developer on 2026-12-01T12:03:34+01:00 ("validé").
Slice 1 is done.

Tests added to the slice (the six existing ones unchanged; they pass at once, the code exists):
- 7: a failed file at index 51, stored directly, is relaunched: status running, index 51 and
  created_at kept, updated_at later.
- 8: a launch, then the file fails, then a relaunch: the second job_id differs from the first.
- 9: a completed file: 409, nothing published, document unchanged.

| id | owner | files | depends_on | acceptance |
|---|---|---|---|---|
| test.launch_2 | test | tests/acceptance/test_leads_prospection_launch.py (append only), pytest.ini (`pythonpath = . src`), tests/fakes.py if needed | - | 9 tests green, bare `pytest` works |
| async.corrections | async | globals/job_message.py (new), routers/handler/modelsIn.py, routers/leads/services.py (imports, AlreadyExists), gcp/__init__.py | test.launch_2 needs | `JobMessage` lives in globals/job_message.py, imported from there; `AlreadyExists` exported by app.gcp; behavior unchanged; 9 tests green |
| orchestrator.skill | orchestrator | .claude/skills/async/SKILL.md (JobMessage location) | async.corrections needs | no stale path |

Dates are stored as UTC ISO 8601 strings (api skill, `model_dump(mode="json")`).

Slice 4 addition: `raw_leads` gains `batch_date` and `rows_today`, checked by the job under the
lease. Two jobs of one file never send more than 50 rows on the same day, and the one that finds
the cap reached sends nothing and schedules nothing. One acceptance test for it.

Corrections applied, 9 tests green. Acceptance file sha256 with tests 7 to 9 (frozen): 55301d74664b132bfcefcad8ddae87f4532d1018126fbbc54f9ba856bcffe6f7.
For the slice 2 contract: the registry must not live in `async_jobs/__init__.py` (importing
`async_jobs.payloads` would load the handlers); an unknown job_type must get 200, so the worker
route cannot type its body as `JobMessage` directly. Simultaneous first launch
(`AlreadyExists` -> 409) is built and not covered by a test.

# Slice 2a, receive

## Contract, slice 2a

Worker routes, hidden from the OpenAPI schema: `POST /pubsub_job` (push envelope, base64 JSON
`JobMessage`) and `POST /cloud_task` (flat `JobMessage`). Both run the handler registered for the
`job_type` and answer its `ApiResponse`:

| Outcome | HTTP | Body |
|---|---|---|
| success | 200 | `data` of the handler |
| message unreadable or unknown job_type | 200 | failed, `InvalidJobMessage` |
| functional failure | 200 | failed, type of the error |
| transient failure, 3 attempts exhausted | 503 | failed, `RetryExhausted` |

Handler `prospect_leads`, payload `{file_id}`, idempotency key `job_id`:
1. `job_runs/{job_id}` is done: success, nothing redone.
2. `raw_leads/{file_id}` is not `running`: success, nothing read or written [A1].
3. Downloads the CSV from Drive and reads it: UTF-8 (BOM accepted), comma separated [A2], header
   row with at least the `email` and `denomination` columns (a missing column blocks the file; an
   empty email value in a row does not, see slice 5); the other expected fields are
   optional and read as null when missing; any other column is ignored. Row 1 is the first data
   row.
4. Stores the completion marker `job_runs/{job_id}` and answers `data {file_id, leads}`, `leads`
   being the number of data rows. Nothing is sent in this slice.

Functional failures: file unknown on Drive (404); any refusal of Drive (403): rights, quota, or a
file that is not a downloadable CSV (a Google Sheet) [A3] (developer, 2026-12-01: a 403 is never
retried by the job); not UTF-8; no `email` or no `denomination` column.
They set `raw_leads/{file_id}` to `failed` (and `updated_at`, the rest kept), so that the file can
be corrected and launched again. Any other Drive or Firestore error is transient: 3 attempts,
then 503, the file stays `running` and the message is redelivered.

Nothing from the CSV is logged or returned, except the number of rows.

Documents: `JobRun {job_type, status, created_at, updated_at}`, id `job_id`.
`DriveClient.download` raises `DriveFileError` (exported by `app.gcp`) for a 404 or a 403; other
errors are unchanged. An error type `FunctionalJobError` is answered for every refused file, with a
clear message. A redelivered or ignored message answers `data {file_id}`. A failed write of the
`failed` status is transient.
Registry: `async_jobs/registry.py`, imported only by the worker routes' service.
2b extends this handler before its first release: the "never edit a handler" rule applies after.

## Triage, slice 2a

A (answered by the developer, 2026-12-01: the three proposals are accepted):
- **A1** a message arrives for a file that is not running (`failed`, e.g. a publish timeout whose
  message was in fact delivered; or `completed`). Proposed: ignored, answered as a success.
- **A2** separator. Proposed: comma only; a semicolon file has no `email` column, so it fails.
- **A3** Google Sheet. Proposed: refused, with an error asking for a CSV file.

B: message launched by the endpoint reaches the handler and the CSV is counted (Pub/Sub); same
through Cloud Tasks; redelivered message reads nothing again; unreadable message; unknown Drive
file; Google Sheet; Drive refusing access (403 rights) without retry; `email` column missing;
`denomination` column missing; unexpected columns (`sent` = yes included) ignored;
Drive outage -> 503 and file still running;
file not running.

C (neither built nor tested): `raw_leads` document missing or damaged; unknown job_type beyond the
unreadable message case; files over 10 MB; CSV edited during the job; outage longer than every
redelivery (F1, slice 4); authentication of the worker routes (Cloud Run IAM, outside the code).

## Units, slice 2a

| id | owner | files | depends_on | acceptance |
|---|---|---|---|---|
| gate.triage 2a | HUMAN | - | - | A1 to A3 answered: done |
| test.receive | test | tests/acceptance/test_leads_prospection_receive.py, conftest.py and fakes.py (extended only) | gate.triage 2a gates | red for the right reason, twice |
| gate.tests 2a | HUMAN | - | test.receive needs | explicit validation |
| async.drive_error | async | gcp/drive.py, gcp/__init__.py | gate.tests 2a gates | DriveFileError raised and exported |
| async.receive | async | routers/handler/**, async_jobs/registry.py, async_jobs/prospect_leads.py, globals/error.py (FunctionalJobError), globals/job_run.py, globals/enum/collection.py (JOB_RUNS), requirements.txt (backoff 2.2.1, approved) | async.drive_error needs | slice tests green after the mount |
| orchestrator.mount_handler | orchestrator | main.py (include_router) | async.receive needs | app starts |
| review.crosscut 2a | review | .claude/reviews/leads-prospection.md | build units observes | report written |
| gate.code 2a | HUMAN | - | - | explicit validation |

gate.triage (2a): **open** (2026-12-01T12:57:25+01:00). gate.tests (2a): **open**. The 12 tests
and the three details were validated by the developer on 2026-12-01T14:59:34+01:00 ("ok pour les tests,
implémente"). Frozen sha256 of test_leads_prospection_receive.py:
89a5a80bf99749fe9ec1be659a66faacacb57c866dda8e4aa2c466d8ad9d3140

Built, 21 tests green. gate.code (2a): **open**. Code validated by the developer on
2026-12-01T20:23:32+01:00 ("2a validé"). Slice 2a is done.

Decisions of the developer at gate.code 2a:
- Review findings 1 (stray quote swallows rows) and 3 (reason of a refusal not logged): corrections
  proposed, declined ("les corrections ne sont pas nécessaire"). Not built.
- The lease (one job at a time, all files) stays in slice 4.

To settle in the next contracts: findings 2 and 7 in 2b; findings 4, 5 and 8 in slice 4.
Slice 4 lease: taken first, then `job_runs/{job_id}` is read under it, so that two simultaneous
deliveries of one message run the job once. Busy: 503. It expires, so a crash never blocks the jobs.
Until then, simultaneous deliveries both run the handler.
