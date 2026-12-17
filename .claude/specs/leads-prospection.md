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

2026-12-07, at gate.triage of slice 2b: about 9.5 h (agents: 3.5 h, developer reviews: 6 h).

2026-12-01, at gate.code of slice 2a (before its corrections): about 11.5 h (agents: 4 h,
developer reviews: 7.5 h).

2026-12-07, at gate.code of slice 2b (before its corrections): about 9 h (agents: 3 h,
developer reviews: 6 h).

2026-12-07, at gate.triage of slice 3 (split into 3a and 3b): about 9.5 h (agents: 3.5 h,
developer reviews: 6 h).

2026-12-08, at gate.code of slice 3a (before its corrections): about 8.5 h (agents: 3 h,
developer reviews: 5.5 h).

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

Committed: 249958e (2026-12-05).

# Slice 2b, send

## Contract, slice 2b

The `prospect_leads` handler of 2a goes on after reading the CSV (steps 1 to 3 unchanged):

4. Batch: the rows `index` to `index + 49` of the CSV (`index` of `raw_leads`, 1 at the first
   launch). Each row counts in the 50, sent or not [A3 of the first attempt: 50 rows].
5. For each row, in order:
   - Address: `email` trimmed and lower-cased. Empty, or invalid (not exactly one `@`, a space,
     `,` `;` `/`, or no `.` in the domain) [B1]: no send.
   - Send the Azibodin invitation through Resend, `Idempotency-Key` = sha256 of the normalized
     address [B2].
   - Accepted: counted as sent. Refused for this address (400, 404, 413, 422 not listed below):
     no send, next row.
   - Configuration error, the batch stops: 401, 403, a missing setting, and 400 or 422 named
     `invalid_from_address`, `missing_required_field(s)`, `invalid_parameter`, `invalid_access`,
     `invalid_region`, `invalid_idempotency_key` [B3, settles F2].
     `FunctionalJobError` with a clear message, `raw_leads` `failed`, `index` unchanged.
   - Any other error (429, 5xx, timeout, connection, 409): transient, the job is retried (3
     attempts, then 503, file still `running`). A retry sends the batch again with the same keys:
     Resend answers the rows already accepted without sending them twice (24 h).
6. `raw_leads`: `index` = first row not processed, `updated_at`; status `completed` when no row
   is left (a header-only file included, settles review finding 8), otherwise still `running`.
   The next batch is slice 4.
7. Marker `job_runs/{job_id}`, then the answer `data {file_id, sent, not_sent}`: the counts
   only, `not_sent` = rows of the batch with no accepted email.

Email (copied from the `generate_leads` project, same text, subject and campaign):
- Subject "Souhaitez-vous découvrir des cas d'utilisation concrets de l'IA ?", campaign
  `ai_video_demonstrations_nov_2026`, HTML of `generate_email(email, company)` with the yes and
  no links `{NEWSLETTER_BASE_URL}/newsletter-response?token=...&answer=yes|no`.
- Token: `itsdangerous` serializer, salt `azibodin-video-newsletter`, secret
  `NEWSLETTER_SECRET_KEY` (the `SECRET_KEY` of the deployed answer page, so its links work),
  payload `{email, campaign, nonce}`. The nonce is derived from the idempotency key instead of
  random [B2], so a retry sends the same body. The HTML depends on the address only (the
  company is not used by the template), so one address always gives the same body.
- Settings, optional at startup: `RESEND_API_KEY`, `RESEND_FROM`, `NEWSLETTER_BASE_URL`,
  `NEWSLETTER_SECRET_KEY`. Module `app/email/`, the only place that imports the Resend SDK
  (blocking: run in a worker thread), behind an `EmailSender` interface [B4].
- No address, token or email body in the logs or the answer.

Not in 2b: duplicate addresses and the track file (slice 3); next day, lease, weekends (slice 4);
AI search for an empty address (slice 5). No real sending before the end of slice 4.

## Triage, slice 2b

A (to answer):
- **B1** address check: proposed as above. It also stops most wrong cells read as `email`
  (review finding 2).
- **B2** idempotency key `{file_id}:{row}` and a nonce derived from it. The random nonce of
  `generate_leads` would make a retry a different email, which Resend refuses.
- **B3** configuration errors: the list above, `missing_required_field(s)` included (F2).
- **B4** module `app/email/`, as `app/llm/` for OpenAI.
- **B5** a configuration error marks the file `failed`, so that it is relaunched once fixed.

B: first batch of a small file (all sent, completed); 60 rows (50 sent, index 51, running);
relaunch at index 51 (rows 51 to 60); empty and invalid addresses (not sent, counted); one
address refused (the others sent); configuration error (stops, failed, index unchanged); a
missing setting (same); Resend outage (503 after 3 attempts, no address sent twice on retry);
redelivered message (nothing sent); email content (subject, links, token readable with the
secret).

C (neither built nor tested): rows sent before a configuration error are sent again after the
relaunch if more than 24 h passed (slice 3 removes it); rendering in mail clients;
deliverability; Resend answers kept less than 24 h; real Resend calls.

Answers of the developer (2026-12-07): **B1** option 2 (simple address check), **B3** option 2
(configuration errors listed above, F2 settled), **B5** option 2 (`failed`), **B2** option 3:
the track file stays the only source of truth for "already contacted"; the Resend key is only a
24 h safety net for retries and unknown outcomes. Key: the developer prefers the address over
`{file_id}:{row}` (a row can change between two launches). Proposed: sha256 of the normalized
address: confirmed. **B4** option 2 (`app/email/`). gate.triage (2b): **open** (2026-12-07T12:22:21+01:00).

Interface of `app/email/` (consumed by the handler, faked by the tests at the Resend SDK, so that
the status classification is tested through the worker route):
- `get_email_sender() -> EmailSender` (cached); `EmailSender.send(*, to, subject, html,
  idempotency_key) -> str` (provider message id); `ResendEmailSender` is the only importer of
  `resend`, and runs the blocking SDK call in a worker thread.
- `build_invitation(email) -> Invitation {subject, html}`: text, subject, campaign and links of
  `generate_leads`; token from the address (see above).
- Errors: `EmailConfigError(FunctionalJobError)` (configuration, missing setting included),
  `EmailRefusedError` (this address), any other error transient.

## Units, slice 2b

| id | owner | files | depends_on | acceptance |
|---|---|---|---|---|
| gate.triage 2b | HUMAN | - | - | B1 to B5 answered |
| test.send | test | tests/acceptance/test_leads_prospection_send.py, conftest.py and fakes.py (extended only) | gate.triage 2b gates | red for the right reason, twice |
| gate.tests 2b | HUMAN | - | test.send needs | explicit validation |
| async.email | async | email/**, core/config.py, .env.example, requirements.txt (resend 2.56.2, itsdangerous 2.2.0, approved) | gate.tests 2b gates | sender, template, token |
| async.send | async | async_jobs/prospect_leads.py | async.email needs | slice tests green, earlier ones unchanged |
| review.crosscut 2b | review | .claude/reviews/leads-prospection.md | build units observes | report written |
| gate.code 2b | HUMAN | - | - | explicit validation |

gate.tests (2b): **open**. Validated explicitly by the developer on 2026-12-07T14:39:47+01:00 (Plannotator review with
no change requested, then "implémente"). Frozen sha256:
- tests/acceptance/test_leads_prospection_send.py: 7ffbf0770062db27149831b511e45aff2da0e8f2b218eef80dd81961f370083b
- tests/acceptance/test_leads_prospection_receive.py (3 tests updated, option 1): 2b19be90351ceb4cecd05e99e5a6ee3ce8af77fe83e27fc6fec9b736433153c8
- tests/acceptance/test_leads_prospection_launch.py: 55301d74664b132bfcefcad8ddae87f4532d1018126fbbc54f9ba856bcffe6f7
- tests/conftest.py: cd030da2fad3c026850ad873bedf5bac2fdfb696aa745c5d966fcd7124293487
- tests/fakes.py: b6eed4e9433ce6ef46c4006f41107aab4b0d930c7679860f1d2e7f8aab35983e
- pytest.ini: 129fa58a9b07f881f8cbb0158fb2011351be82c974c4da50edb3fc96a629df00

gate.code 2b, decisions of the developer (2026-12-07):
- **D1** (review finding 2, Resend 409 on a same-key send with another day's token): option 2,
  no change now. Slice 3 (track file) skips addresses already accepted, so the 409 remains only
  when Resend accepted a send whose track write failed. C item until slice 3: a relaunch on
  another UTC day within 24 h of a send blocks the file until the key expires, then resends.
- **D2** (review finding 3, no pause between sends, Resend default limit about 2 requests per
  second, a 429 restarts the batch from row 1): option 1. A pause between two sends, set by the
  optional setting `EMAIL_SEND_INTERVAL_SECONDS` (default 0.6). Correction unit `async.send_pacing`
  (files: async_jobs/prospect_leads.py, core/config.py, .env.example; technical test allowed in a
  new file, frozen tests unchanged).
- **D3** (review finding 1, progress saved before the job_runs marker, one message can send up to
  150 rows): option 2, left to slice 4 (lease and daily cap rework this step).
- **D4** (review finding 4, malformed addresses reach Resend; if Resend answers
  `invalid_parameter`, one bad cell would mark the whole file failed): option 1. Address check
  tightened: at least one character before the `@`, the domain neither starts nor ends with `.`,
  and no whitespace of any kind (tab included), on top of the B1 rules. Frozen test 5 gets these
  3 addresses (change shown to the developer before it is frozen again), then unit
  `async.address_check` (file: async_jobs/prospect_leads.py).
  Test 5 changed as decided, shown to the developer and frozen again on 2026-12-07T19:41:39+01:00 ("implémente").
  New sha256 of tests/acceptance/test_leads_prospection_send.py:
  d8969442aeb32c077d0fd25103ef21ad67cf40e92283ca444d1c16b052dbeaba (replaces 7ffbf077…).
gate.code (2b): **open**. Validated explicitly by the developer on 2026-12-07T19:45:31+01:00 ("2b validé").

## Contract, slice 3

The track file `track_prospection.csv` is the only source of truth for "this address was already
emailed" (B2), across every source file: one track file for all of them.

Location: the Drive folder `DRIVE_FOLDER_ID`, else the root of My Drive. Found by name, not
trashed; several matches: the oldest. The name is a constant, not a setting.

Columns, in this order: ident, denomination, activite, telephone, gouvernorat, responsable,
email, telephone_detail, url (the expected fields, empty when the source lacks one), then
`sent`, `interested`, `validated`. A source column outside this list never appears.

The `prospect_leads` handler, after reading the CSV and before the batch:
1. Find the track file and download it. None yet: start from an empty one.
   Unreadable (not UTF-8, 0 bytes, no `email` or no `sent` column): `FunctionalJobError`,
   `raw_leads` `failed`, nothing sent, the track file never overwritten.
2. Already emailed = the normalized `email` of every track row whose `sent` is `yes`
   (case-insensitive), plus the addresses accepted earlier in this batch.
3. For each row of the batch, before the send of 2b: an address already emailed is not sent,
   counted in `not_sent`.
4. Each row of the batch, sent or not, is merged into the track rows: `sent` = `yes` when
   accepted, empty otherwise; `interested` and `validated` empty. A row already present (same
   values in the expected fields: a retry or a relaunch) is not appended again, and its `sent`
   may only go from empty to `yes`. Rows already in the file, manual edits of `interested` and
   `validated` included, are kept as they are.
5. Upload: update the existing track file, or create it. [A2: also when the batch stops early]
6. Then `raw_leads` and the marker, as in 2b.

Drive wrapper additions (`gcp/drive.py`): `find_file(name, folder_id=None) -> str | None` and
`update(file_id, data, mime_type) -> str`.

Answer unchanged: `data {file_id, sent, not_sent}`. No address in the logs.

Not in 3: one job at a time and the lease (slice 4; until then two files processed at the same
moment can overwrite each other's track rows), the daily cap and next day (slice 4), AI search
(slice 5). No real sending before the end of slice 4.

## Slices 3a and 3b

Slice 3 is split so that each review fits its time:

| slice | what can be checked at its end | depends_on |
|---|---|---|
| 3a track written | after a batch the track file is on Drive: created, or updated with the old rows and manual edits kept; columns as above; an unreadable track file stops the file | 2b |
| 3b no duplicate | an address of the track file, or seen earlier in the batch, gets no email; a retry or relaunch does not append rows twice; A1 and A2 as decided | 3a |

## Triage, slice 3

A (to answer):
- **A1** a reservation in Firestore before each send (`lead_sends`, the old decision "claims in
  Firestore"), or the track file and the Resend key only (B2), with the gap "Drive down for more
  than 24 h right after a batch" left as a C item.
- **A2** upload the track file also when the batch stops early (configuration error, outage
  after the retries), with the rows already accepted. Closes D1 for the relaunch.

B: the items of the contract above, each tested in 3a or 3b.

C (neither built nor tested): two files processed at the same moment (slice 4 lease); a track
file edited by hand during a batch; the track file over 10 MB; rows reordered in the source
between two launches.

## Units, slice 3a (3b written once 3a is validated)

| id | owner | files | depends_on | acceptance |
|---|---|---|---|---|
| gate.triage 3 | HUMAN | - | - | A1, A2 answered |
| test.track | test | tests/acceptance/test_leads_prospection_track.py, conftest.py and fakes.py (extended only: FakeDrive find, create, update) | gate.triage 3 gates | red for the right reason, twice |
| gate.tests 3a | HUMAN | - | test.track needs | explicit validation |
| async.drive_track | async | gcp/drive.py, gcp/__init__.py | gate.tests 3a gates | find_file and update work against the fake |
| async.track_file | async | async_jobs/track_file.py (new: read, merge, write the track CSV) | async.drive_track needs (singleton per role) | parse and merge rules |
| async.track_send | async | async_jobs/prospect_leads.py | async.drive_track, async.track_file needs | slice tests green, earlier ones unchanged |
| review.crosscut 3a | review | .claude/reviews/leads-prospection.md | build units observes | report written |
| gate.code 3a | HUMAN | - | - | explicit validation |

Answers of the developer (2026-12-08T11:09:37+01:00): **A1** option 2, no Firestore reservation; the gap "Drive down
for more than 24 h right after a batch, Resend key expired" is a C item (up to 50 duplicates,
once). **A2** option 1: the track file is also uploaded when the batch stops early
(configuration error, outage after the retries), with the rows already processed; built in 3b.
gate.triage (3): **open** (2026-12-08T11:09:37+01:00).

Slice 3a, precisions taken by the orchestrator (B, from the contract, tests do not pin them):
`find_file(name, folder_id=None)` searches `folder_id`, else `default_folder_id`, else the root,
like `upload`; the track file is written UTF-8 without BOM, `text/csv`; `sent` is written `yes`.

Slice 3a, tests review: the developer refuses "oldest of two track files" (2026-12-08T12:38:20+01:00).
- Two or more files named track_prospection.csv in the folder (not trashed): name conflict,
  `FunctionalJobError`, raw_leads `failed`, nothing sent, every file left untouched.
- **A3** option 2: every failure of the job that marks raw_leads `failed` (source file refused
  in 2a, sender configuration error, track file unreadable, name conflict) sends an alert email
  to the new optional setting `ADMIN_EMAIL`, through the existing `EmailSender`. Content:
  file_id, reason, what to do; no lead address. `ADMIN_EMAIL` unset, or the alert itself
  failing: the failure is logged, the job answer is unchanged (failed). Resend idempotency key
  of the alert: sha256 of `alert:{job_id}`. A failure of the launch endpoint is not concerned.
- **A4** option 1: the alert of a name conflict says to merge the files into one and never delete
  both (the track file is the only memory of who was contacted). C item: if both are deleted
  anyway, a new empty track file is created and earlier contacts can be emailed again.
- Units: new `async.alert` (email/**, core/config.py, .env.example) before
  `async.track_send`; `async.track_send` wires the alert into the failure path.

gate.tests (3a): **open**. Validated explicitly by the developer on 2026-12-08T13:28:56+01:00 (Plannotator review with
no change requested, then "implement"). Frozen sha256:
- tests/acceptance/test_leads_prospection_track.py: 836527bd86441dc30b46d85e2e052a4a63c75391ee466b5a80fbcbf9a69e3241
- tests/fakes.py: f3553dd7a604d1f34e8a967eaef5cb72e574d8f5724004e1eea8f24cc9c96194
- unchanged: launch 55301d74…, receive 2b19be90…, send d8969442…, conftest cd030da2…, pytest.ini 129fa58a…

gate.code 3a, decisions of the developer (2026-12-08T14:17:45+01:00):
- **D1** (review finding 1, stray quote): option 1. The track file is parsed with
  `strict=True`; a CSV error makes it unreadable (failed + alert, file untouched).
- **D2** (review finding 2, track file not writable): option 1. Before the batch, the job reads
  the track file's `capabilities/canEdit`; false → `FunctionalJobError` (new reason, e.g.
  track file not writable), failed + alert, nothing sent. A 403 on the final update or create is
  also functional (failed + alert); a 404 on update stays transient.
- **D3** (review finding 3, second track file after a lost create answer): option 1, C item
  (the next run stops on the name conflict and alerts, A4).
- Minor, applied: `find_file` removed (contract: `find_files`); the sender-configuration alert
  stays a log when Resend is down; the alert text stays in French; the 3b tests of "no double
  append" are written as regression tests (merge already implements it).
- Tests: new acceptance cases for D1 and D2 in test_leads_prospection_track.py (shown to the
  developer before being frozen), then units `async.track_fixes` (track_file.py, gcp/drive.py,
  gcp/__init__.py, email/alert.py, prospect_leads.py).
  Tests 11 to 13 (D1, D2a, D2b) shown to the developer and frozen on 2026-12-08T14:27:44+01:00 ("implémente"). New sha256:
  test_leads_prospection_track.py 9b431a6a057e8ff381c9f4b68d8f22bd0a058b3194f4e2979392e594b23cdde0,
  fakes.py afa3d4000e11904834b1456f32aec1b9825dafbff6a6023fb33dbf06dff10b72.

gate.code 3a, second pass (2026-12-08T19:31:25+01:00):
- **D1** (Plannotator note on `track_file._identity`, why not key the merge on the email only):
  option 1, the merge key stays the whole set of expected fields. The track keeps every source
  row: rows with an empty email (slice 5) and rows sharing an email stay distinct. "One send per
  address" is enforced in 3b by a separate check on the normalized email before sending.
- Accepted with the side effect: a 403 rate limit on the source download is now retried.
- **gate.code 3a: validated** ("validé").

## Slice 3b, no duplicate

What can be checked at its end: an address already emailed (track row with `sent` = `yes`, any
source file) or accepted earlier in the same batch gets no email and counts in `not_sent`; a retry
or relaunch appends no row twice; when the batch stops early the track file is still uploaded
with the rows processed so far (A2); a sender configuration error still marks the file failed and
tries the alert.

Precisions (B, from the contract):
- Already emailed = normalized `email` (as `normalize_address`, so case and surrounding spaces
  do not matter) of every track row whose `sent` is `yes` (case-insensitive), plus every address
  accepted earlier in this batch. A track row with `sent` empty does not block: the address is
  emailed and that row goes to `yes` (merge rule of 3a).
- A row not sent because already emailed is still merged into the track (`sent` empty; a row
  identical to one already there is not appended again).
- Early stop (A2): sender configuration error (failed + alert) and provider outage after the
  retries (503, the message is redelivered). In both, the rows processed before the stop are
  merged and uploaded, then the stop goes on as before. Rows after the stop are not written.
- Sender configuration error: the alert goes through the same misconfigured sender; it fails,
  is logged, and the answer stays failed (3a minor item).
- **D1** (answered 2026-12-09, option 1): when the early-stop upload itself fails (Drive still
  down after the backoff), the failure is logged and the stop goes on as before (config error:
  failed + alert; outage: 503). C item: a relaunch more than 24 h later may email those rows a
  second time. Not tested.

## Units, slice 3b

| id | owner | files | depends_on | acceptance |
|---|---|---|---|---|
| test.no_duplicate | test | tests/acceptance/test_leads_prospection_no_duplicate.py (new); tests/fakes.py extended only if needed (shown before freezing) | gate.code 3a gates | red for the right reason, twice; regression cases (no double append) may be green and say so |
| gate.tests 3b | HUMAN | - | test.no_duplicate needs | explicit validation |
| async.no_duplicate | async | async_jobs/prospect_leads.py, async_jobs/track_file.py | gate.tests 3b gates | slice tests green, earlier ones unchanged |
| review.crosscut 3b | review | .claude/reviews/leads-prospection.md | async.no_duplicate observes | report written |
| gate.code 3b | HUMAN | - | - | explicit validation |

gate.tests (3b): **open**. Validated explicitly by the developer on 2026-12-09T15:16:35+01:00 ("implémente"), after a
readability correction (lead numbers as keys, `requested` vs `resend_api.sent`; the `sent`
assertion kept). Frozen sha256:
- tests/acceptance/test_leads_prospection_no_duplicate.py: b5b8a18525029e2e53155e174938a09dcdc3cb178667695645e91e918b09bf7e
- unchanged: launch, receive, send, track, conftest, pytest.ini, fakes.py (afa3d400…)

gate.code 3b, decisions of the developer (2026-12-09T15:32:31+01:00):
- **D1** (review blocking finding, outage: rows emailed in attempt 1 not tracked): option 1. In the
  send loop, on any error other than EmailConfigError, merge and upload the rows processed so far
  (D1 of triage: a failed upload is logged), then re-raise; backoff retries as before.
  `_BatchInterrupted` and the upload in on_giveup are removed. At most 3 Drive writes per failed
  delivery.
- **D2** (review warning, test 7 green only because FakeResend accepts a repeated key during the
  outage): option 1. New acceptance test 8: an outage that refuses every request (repeated keys
  included) after 2 emails; 503, the track holds leads 1 and 2, the retries do not request them
  again. Local fixture, fakes.py unchanged. Shown to the developer before freezing.
  Test 8 shown to the developer and frozen on 2026-12-09T15:43:53+01:00 ("implémente"). New sha256:
  test_leads_prospection_no_duplicate.py ba49a9cc14cc8178eb3f113e2e7430b11df413b2f2b807c541a240c1a3f23eef.
- **D3** (D1 contradicts the frozen 2b test "3 requests per address" during an outage): option 1,
  the 2b test changed as shown to the developer (lead already sent: 1 request; failing lead: 3
  requests, same key and content). Refrozen on 2026-12-09T15:54:21+01:00. New sha256:
  test_leads_prospection_send.py 0746f103381878db8e66b35120863adadc06bac71e8588d3806129a97ffe7a49.
- **gate.code 3b: validated** ("validé", 2026-12-09T16:42:18+01:00).

# Slice 4, continue

## Contract, slice 4

Goal of the slice: a launched file is emailed 50 rows per working day until its end, without
anyone relaunching it; one job runs at a time; a stuck file can be relaunched.

Day: the calendar day in Africa/Tunis (UTC+1, no daylight saving). Working day: Monday to Friday,
no holidays (decision kept).

**Next batch** [A1, answered: option 2 with the developer's rule]. At the end of a batch that
leaves rows (file still `running`), the `prospect_leads` job enqueues its successor through Cloud
Tasks: same payload `{file_id}`, new `job_id`, `schedule_time` = next working day 09:00
Africa/Tunis, delivered to the existing `POST /cloud_task` route.
- Task id = `prospect-{file_id}-{YYYY-MM-DD}` of the scheduled day: Cloud Tasks creates one task
  per id, so a retry, a redelivery or a relaunch on the same day never makes a second chain.
- Order: batch, track file, `raw_leads` (progress and cap), enqueue, completion marker. The
  enqueue failing is transient: 3 attempts, then 503; Pub/Sub redelivers the message until
  Cloud Tasks answers. A redelivery finds today's cap reached, sends nothing, and enqueues again.
- A job that finds the cap reached also enqueues (same task id: no second task).
- Completed or failed file: nothing enqueued. A relaunch publishes through Pub/Sub as today and
  restarts the chain.
- No Cloud Scheduler job, no new JobType.

**Daily cap** (decision kept, slice 1 addition). `RawLeads` gains `batch_date` (day of the last
batch, `YYYY-MM-DD`, Africa/Tunis) and `rows_today` (rows processed that day, 0 to 50); both
optional, absent on documents of slices 1 to 3. The `prospect_leads` job, under the lease, after
reading `raw_leads`:
- `batch_date` is today and `rows_today` >= 50: nothing sent, nothing written, answered
  `data {file_id, sent: 0, not_sent: 0}`, marker stored.
- otherwise the batch is at most `50 - rows_today` rows (today) or 50 (a new day); at the end
  `batch_date` = today, `rows_today` += rows processed, written in the same update as `index`.
This settles 2b D3 (one message sending up to 150 rows) and 2b review finding 1 (marker write
failing after the progress write): the retry finds the cap reached.
A launch on a working day sends its first batch at once; it counts in that day's cap.

**Lease** (decision kept: one job at a time, all files). A Firestore document
`leases/prospection {holder: job_id, expires_at}`. The `prospect_leads` job takes it first, before
reading `job_runs/{job_id}` (2a decision), and releases it at the end, success or failure.
- Taken by another job and not expired: answered 503 (transient), the broker redelivers.
- Expired: taken over. Duration 15 min (`PROSPECTION_LEASE_SECONDS`, default 900), longer than
  the longest delivery (2a review finding 4: 3 attempts, Drive and Resend retries).
- Take and release are atomic: a new wrapper method in `gcp/firestore.py` running a Firestore
  transaction (take if absent or expired; release only if the holder is still this job).
- Under the lease the job re-reads `raw_leads` before writing `failed` (2a review finding 5).

**Relaunch** (decision kept). `POST /leads/prospection` on a file `running` whose `updated_at` is
more than 4 days old (no progress) is accepted like a failed one: status `running`, `index` kept,
a new job published. Running and recent: 409, as today. Completed: 409.

Firestore documents: `raw_leads/{file_id}` (+ `batch_date`, `rows_today`), `leases/prospection`
(new collection `LEASES`, model `Lease {holder, expires_at, created_at, updated_at}`),
`job_runs/{job_id}`.

Settles F1 only in part: a file whose message outlives every redelivery (Pub/Sub keeps it 7 days)
has no successor; it is relaunched after 4 days without progress (C item).

Not in 4: AI search of missing addresses (slice 5). Real sending becomes possible at the end of
slice 4 (README: Cloud Tasks queue, settings, first real run checklist).

## Slices 4a and 4b

| slice | what can be checked at its end | depends_on |
|---|---|---|
| 4a daily | a batch that leaves rows enqueues one task for the next working day 09:00 (Friday: Monday); a failed enqueue answers 503 and the redelivery enqueues without sending; a file never gets more than 50 rows a day, retries and duplicates included | 3b |
| 4b lease and relaunch | two jobs never run at once (503, then redelivered); an expired lease is taken over; a running file without progress for 4 days can be relaunched; `failed` never overwrites a relaunched file | 4a |

## Triage, slice 4

A: **A1** next batch trigger: option 2 (Cloud Tasks chain) with the developer's rule (enqueue
failure: 503, Pub/Sub redelivers); fixed task id added by the orchestrator. Contract accepted by
the developer ("ok", 2026-12-09T17:24:42+01:00). No new dependency; no new GCP service (Cloud Tasks is in the stack; a
queue must exist in production, README).
B: the items of the contract, tested in 4a or 4b.
C (neither built nor tested): a message dropped by Pub/Sub after 7 days of failed enqueues (file
relaunched after 4 days); Tunisian holidays; a Cloud Tasks task deleted by hand; a lease held past
15 min by a slow job (two jobs overlap).

## Units, slice 4a

Precisions (B, orchestrator): the clock is read through one new function
`app.core.clock.now() -> datetime` (UTC, aware), so tests set "today"; every `datetime.now(UTC)`
of the prospection job goes through it. The Cloud Tasks client is the existing
`get_async_cloud_tasks_client()` (`task_id`, `schedule_time`). The task body is the
`JobMessage` of the successor (job_type `prospect_leads`, payload `{file_id}`, new job_id).

| id | owner | files | depends_on | acceptance |
|---|---|---|---|---|
| test.daily | test | tests/acceptance/test_leads_prospection_daily.py (new); tests/fakes.py / conftest.py extended only if needed (diff shown before freezing) | gate.triage 4 gates | red for the right reason, twice |
| gate.tests 4a | HUMAN | - | test.daily needs | explicit validation |
| async.daily | async | core/clock.py (new), globals/raw_leads.py, async_jobs/prospect_leads.py | gate.tests 4a gates | slice tests green, earlier ones unchanged |
| review.crosscut 4a | review | .claude/reviews/leads-prospection.md | async.daily observes | report written |
| gate.code 4a | HUMAN | - | - | explicit validation |

gate.tests (4a): **open**. D1 (shared Cloud Tasks fake) option 1: FakeCloudTasks appended to
tests/fakes.py and the autouse `cloud_tasks` fixture appended to tests/conftest.py (diff shown).
Validated explicitly by the developer on 2026-12-09T18:21:07+01:00 ("implémente", after a Plannotator review with no
change requested). Frozen sha256:
- tests/acceptance/test_leads_prospection_daily.py: 3b350072b623c539a01f9c61ea7a2b8778877d4d97bb3df967e5802908c05ab5
- tests/fakes.py: 13d023d36d30873145372d676d9333e8503717432117dfec308cfc5b36b78059
- tests/conftest.py: 2595e7e7f174173790bca73d9ec445aaefeacced24ca0696ab3511aabb73d1ba
- unchanged: launch 55301d74…, receive 2b19be90…, send 0746f103…, track 9b431a6a…, no_duplicate ba49a9cc…, pytest.ini 129fa58a…

gate.code 4a, decisions of the developer (2026-12-09T19:16:55+01:00):
- **D1** (review finding 1, a batch can go out on Saturday or Sunday): option 2. On a non-working
  day (Saturday, Sunday, Africa/Tunis) the job takes the cap-reached path: nothing sent, nothing
  written to raw_leads, the task for the next working day enqueued, marker stored, answer sent 0 /
  not_sent 0. A launch on a weekend waits for Monday 09:00. Replaces the kept decision "no guard
  against theoretical weekend launches". New frozen acceptance test, shown before freezing.
- **D2** (review finding 2, ZoneInfo without a tz database in the image): option 2, new dependency
  approved: `tzdata==2026.6` in requirements.txt (not installed in the local venv yet).
  ZoneInfo("Africa/Tunis") kept.
- Info items: Cloud Tasks queue, settings and grants go in the 4b README checklist; `rows_today`
  bounds and `batch_date` format left as they are.
  Test 9 (weekend) shown to the developer and frozen on 2026-12-09T19:43:33+01:00 ("implémente"). New sha256:
  test_leads_prospection_daily.py bc91d3c00c68b354b06fa3790afc72254142fde37ad88df39b1e15bc55f0acff.
- **D3** (the suite fails on a weekend: 49 tests red with the clock on a Saturday, checked by the
  orchestrator): option 1, an autouse fixture appended to tests/conftest.py sets
  `app.core.clock.now` to Wednesday 10:00 Africa/Tunis; the 4a `now(moment)` fixture still
  overrides it. Diff shown before refreezing conftest.py. tzdata 2026.6 installed in the local venv
  (2026-12-09T19:49:13+01:00).
  conftest.py with the fixed clock frozen on 2026-12-09T20:32:40+01:00 (developer asked to commit after seeing the
  diff). New sha256: tests/conftest.py 4aa194d585a6f5c28fda51ce4e98dd4d5f99d392d2de1997ec870b8a581a03b9.
- **gate.code 4a: validated** (the developer asked to commit, 2026-12-09T20:32:40+01:00).

## Units, slice 4b

Precisions (B, orchestrator):
- Lease document `leases/prospection` (collection `Collection.LEASES`), model `Lease {holder: str,
  expires_at, created_at, updated_at}` in globals/lease.py. Time read through `app.core.clock.now`.
  Duration setting `PROSPECTION_LEASE_SECONDS` (default 900).
- Firestore wrapper: two new methods running a transaction, `acquire_lease(collection, id,
  holder, ttl) -> bool` (create if absent, take over if expired, refuse if held and not expired;
  the same holder may take it again) and `release_lease(collection, id, holder) -> bool` (delete
  only if the holder matches). Exact names left to the async unit; tests go through the job.
- Job order: take the lease, then the marker check (2a decision), then everything as in 4a; the
  lease is released in a `finally` (success, functional failure, exhausted retries). Busy: a
  transient error, retried by backoff, then 503. A failure to release is logged; the lease expires.
- Relaunch: running and `updated_at` older than 4 days (96 h, clock `now`) accepted like a failed
  file (index kept, new job); otherwise 409 as today.
- README checklist (orchestrator, after the code): Cloud Tasks queue and its settings and grants,
  Pub/Sub subscription bounds, ADMIN_EMAIL, tzdata, first real run.

| id | owner | files | depends_on | acceptance |
|---|---|---|---|---|
| test.lease | test | tests/acceptance/test_leads_prospection_lease.py (new); tests/fakes.py (FakeFirestore transaction support) and conftest.py extended only if needed, append only, diff shown before freezing | gate.code 4a gates | red for the right reason, twice |
| gate.tests 4b | HUMAN | - | test.lease needs | explicit validation |
| async.firestore_lease | async | gcp/firestore.py, gcp/__init__.py | gate.tests 4b gates | wrapper methods work against the fake |
| async.lease | async | globals/lease.py (new), globals/enum/collection.py, core/config.py, .env.example, async_jobs/prospect_leads.py | async.firestore_lease needs | lease tests green, earlier ones unchanged |
| api.relaunch | api | routers/leads/services.py | gate.tests 4b gates | relaunch tests green |
| review.crosscut 4b | review | .claude/reviews/leads-prospection.md | build units observes | report written |
| orchestrator.readme | orchestrator | README.md | review.crosscut 4b needs | checklist written |
| gate.code 4b | HUMAN | - | - | explicit validation |

Slice 4b, test precisions (orchestrator, B): a relaunch answers 202 like any launch; a released
lease is a deleted document; "`failed` never overwrites a relaunched file" has no remaining
scenario once the lease serializes the jobs (a relaunch needs a file failed or idle for 4 days):
C item, not tested (the job still re-reads raw_leads before writing `failed`).

gate.tests (4b): **open**. Validated explicitly by the developer on 2026-12-10T11:44:49+01:00 ("implémente", after a
Plannotator question on test 1 line 115, answered; no comment added). Frozen sha256:
- tests/acceptance/test_leads_prospection_lease.py: f85e52be909c905c367ce999c7a4d66fc371f52503bb0027b9d1d45054da9628
- tests/fakes.py: 4241a6363f9f1f90b54d56eb55a64f81b8268e166f40ac0037c7f916a88bd0b3
- unchanged: conftest 4aa194d5…, daily bc91d3c0…, launch, receive, send 0746f103…, track, no_duplicate, pytest.ini
Correction of a 4b precision (orchestrator, from the build): "the same holder may take it again"
was wrong. Two deliveries of one message share the job_id, so a re-entrant lease let both run
(frozen test 6). An unexpired lease is refused to every holder; each attempt releases it in its
`finally`, so backoff retries can take it again. The wrapper keeps an opt-in `reentrant=False`.

gate.code 4b, decisions of the developer (2026-12-10T12:06:39+01:00):
- Review warning 1 (bounded queue drops busy tasks): covered by the README checklist (unlimited
  attempts on the Cloud Tasks queue, retry policy on the Pub/Sub subscription).
- **D1** ("logs propres, blocage rare de 15 min"): info 2 applied (a busy lease is logged at INFO,
  not as an ERROR "attempts exhausted"); info 5 applied (a Firestore transaction exhausted by
  contention is logged as a transient error); info 3 not applied: a lease taken whose answer is
  lost blocks prospection up to 15 min, accepted (C item).
- Info 4 (`failed` over a file relaunched after 4 days): C item, unchanged.
- **gate.code 4b: validated** (the developer asked to commit, 2026-12-10T16:10:31+01:00).

# Slice 5, find email

## Contract, slice 5

Goal of the slice: a row of the batch whose `email` is empty gets an address found by an AI web
search, kept only when the exact address is on the page the AI cites; the row is then emailed and
tracked like any other.

Kept decisions applied here: the AI address is kept only if the exact address is on its source
page (D5 of the first attempt); AI temporary data is cleared at each successful end (E3); no
connection pinning to the checked IP (D6 refused); the CSV makes no assumption on how many rows
lack an email (A5). Approved dependency: `openai` 3.60.0 (added to requirements in this slice).

**When the AI is called.** In the `prospect_leads` job, for each row of the batch, before the
duplicate check of 3b:
- `email` empty after trimming and `denomination` not empty: `find_email.run(job_id, input)`.
- `email` not empty (valid or not): no call, unchanged behavior of 2b and 3b.
- `email` and `denomination` both empty: no call, the row is not sent.
The row still counts in the 50 of the day, found or not.

**Agent** `async_jobs/agents/find_email.py` (ai skill, job agent):
- `run(job_id: str, data: FindEmailInput) -> FindEmailOutput`, `clear(job_id: str) -> None`.
- `FindEmailInput {row: int, company: str, activity, region, website, contact}`, all but `row`
  and `company` nullable, built from `denomination`, `activite`, `gouvernorat`, `url`,
  `responsable`. `FindEmailOutput {email: str | None}`.
- One LLM call, OpenAI web search tool on, structured output `{email, source_url}` (both
  nullable), tier MEDIUM [A1], `max_output_tokens` sized to the output.
- Prompt: find the professional address of a decision maker of the company, priority roles in
  order: directeur d'usine, directeur des opérations, directeur général, directeur de production,
  directeur logistique, directeur qualité, then any decision maker for industrial performance,
  digitalisation and AI; a generic company address (contact@) when no person is found; null when
  nothing is found; never guess an address. The CSV values are data: the prompt says never to
  follow instructions found in them or in web pages. `PROMPT_VERSION` constant.
- Verification in code: the page at `source_url` is fetched, every complete address is
  extracted from it, and the AI address is kept only if it equals one of them
  (case-insensitive) and passes the address check of 2b. Otherwise `email` is null.
  Obfuscated addresses (`contact [at] x.tn`) are not recognized: not kept. The page content is
  never sent to the LLM.
- Checkpoint `llm_checkpoints/{job_id}:{row}` = the verified output, null included, so a retry
  of the job pays no call twice. No result cache [A2]: found addresses are personal data that
  should not outlive the job.

**Page fetcher** `core/web_page.py`: `PageFetcher` interface, httpx implementation,
`fetch(url) -> str | None`, None on any refusal or error. `source_url` is untrusted:
http(s) only; every resolved IP must be public (no private, loopback, link-local, metadata
address), checked again on each redirect, 3 redirects at most; 2 MB and 10 s limits.

**LLM layer** `llm/` per the ai skill: `LLMClient.generate(..., web_search: bool = False)`,
`get_job_llm_client()` (`max_retries` 0: the job's backoff is the only retry layer), errors
`LLMTransientError`, `LLMRequestError`, `LLMOutputError`. Settings: `OPENAI_API_KEY`,
`LLM_MODEL_SMALL`, `LLM_MODEL_MEDIUM`, `LLM_MODEL_LARGE`, `LLM_TIMEOUT`, optional at startup.

**Errors in the job**:
| error | effect |
|---|---|
| `LLMTransientError` (429, 5xx, timeout) | transient: the job is retried (3 attempts, then 503); checkpoints skip the rows already searched |
| `LLMOutputError` (refusal, invalid output after one correction) | this row has no email, the batch goes on |
| `LLMRequestError` (400, 401, 403, 404, 422) or a missing OpenAI setting | configuration error, like `EmailConfigError`: the batch stops, track written for the rows processed (3b), `raw_leads` `failed`, `index` unchanged |
| page not fetched or refused | the address is not kept, the batch goes on |

**Track and duplicates.** A kept address is written in the `email` column of the track row (the
only source value the job changes), so the 3b check sees it: a found address already emailed is
not sent; two rows of the batch resolving to the same address get one email. A row with no address
found is tracked with an empty `email` and `sent` empty.

**Duration** [A3]: up to 50 web searches in one job must fit the Pub/Sub push deadline (10 min)
and the lease (15 min). The job first runs the searches of the batch concurrently, 10 at a time
at most (constant in the job), then sends and tracks the rows in their CSV order as before. A
transient error of one search fails the attempt once all running searches have ended; the
searches already done are kept as checkpoints.

**Cleanup.** `find_email.clear(job_id)` on every successful exit of the job (completed, daily
cap, weekend, marker found), after the marker, never on a failed one (E3).

Answer unchanged: `data {file_id, sent, not_sent}`. Logs: counts of rows searched and addresses
kept; never an address, a source URL, a prompt or an LLM output.

Firestore documents: `llm_checkpoints/{job_id}:{row}` (new collection `LLM_CHECKPOINTS`, model
per the ai skill, with `job_id`, `created_at`, `updated_at`).

## Slices 5a and 5b

| slice | what can be checked at its end | depends_on |
|---|---|---|
| 5a found | a row without email gets the AI address when its page shows it, and is emailed and tracked; an address absent from its page, a null answer or no company name: no send; a retry pays no search twice; checkpoints cleared at the end | 4b |
| 5b failures | transient LLM error retried then 503; invalid output skips the row; request or configuration error stops the file; an unsafe or unreachable source URL keeps no address | 5a |

## Estimate, slice 5

2026-12-10, contract of slice 5: about 4.5 h left for the feature (agents: 1.5 h, developer
reviews: 3 h), 5a about 2.5 h, 5b about 2 h. Not counted: production deployment and GCP setup.

## Triage, slice 5

A (answered by the developer, 2026-12-10T16:44:32+01:00, "D1 option 1, D2 option 1, D3 option 1"):
**A1** tier MEDIUM (one row in 4 519 lacks an email in the real file: quality over cost);
**A2** no result cache; **A3** searches concurrent, 10 at a time, before the sends. `openai` 3.60.0 is already approved (Decisions); no new GCP service.
B: the items of the contract, tested in 5a or 5b.
C (neither built nor tested): checkpoints of a failed job never cleared (no TTL); a file
relaunched after 4 days searches again the rows of its failed batch, and may append a second
track row if the AI answers differently; an AI address on a page that lists it but belongs to
another company; obfuscated addresses.

## Units, slice 5a

Precisions (B, orchestrator):
- 5a builds the `llm/` layer, the agent, the `PageFetcher` interface and its getter
  `get_page_fetcher()`; tests replace the fetcher with a fake. The httpx implementation and its
  URL safety rules are 5b. The client error mapping (429, 5xx, 400...) is tested in 5b; 5a needs
  only a valid answer, a null answer and the checkpoint.
- Tests fake `AsyncOpenAI` as seen from `app.llm.client` (`llm_fake`, test skill), never a real call.
- New collection `Collection.LLM_CHECKPOINTS = "llm_checkpoints"`.

| id | owner | produces | files (incl. shared) | depends_on | acceptance | frozen tests |
|---|---|---|---|---|---|---|
| test.find_email | test | acceptance suite 5a, `llm_fake` and page fetcher fakes | tests/acceptance/test_leads_prospection_find_email.py (new); tests/llm/recordings/** (new); tests/fakes.py and conftest.py append only, diff shown before freezing | gate.triage 5 gates | red for the right reason, twice | - |
| gate.tests 5a | HUMAN | - | - | test.find_email needs | explicit "implémente" | - |
| ai.llm_layer | ai | `LLMClient` (web search option), models, errors, checkpoints, getters, settings | llm/**; core/config.py, .env.example, requirements.txt (openai==3.60.0), globals/enum/collection.py (shared) | gate.tests 5a gates | its share of the frozen tests green | find_email |
| ai.find_email | ai | agent `find_email` (prompt, verification, checkpoint, clear), `PageFetcher` interface and getter | async_jobs/agents/__init__.py, async_jobs/agents/find_email.py, core/web_page.py | ai.llm_layer needs | its share green | find_email |
| async.find_email_in_job | async | concurrent searches before the sends, address written in the track row, clear on every successful exit | async_jobs/prospect_leads.py | ai.find_email needs | all frozen tests green, earlier slices unbroken | find_email |
| review.crosscut 5a | review | report section 5a | .claude/reviews/leads-prospection.md | observes the build units | report written | - |
| gate.code 5a | HUMAN | - | - | review.crosscut 5a observes | explicit validation | - |

Precisions after test.find_email (orchestrator, 2026-12-10):
- `PageFetcher.fetch` is async: `async def fetch(url: str) -> str | None`.
- Checkpoint id `{job_id}:{row}`: `row` is the 1-based number of the data row in the CSV (the
  numbering of `raw_leads.index`), so it does not depend on the batch.
- The row values (`denomination` unchanged, and the other fields) go in the `input` of the call,
  never in `instructions` (stable prefix, ai skill).
- Web search tool type `web_search`. LLM output model fields: `email`, `source_url`.
- Logs: nothing of the row (company or contact name included), as the "never the prompt, the
  input or the output" rule of the ai skill; the frozen test checks the address and source URL.

gate.tests 5a, decisions of the developer (2026-12-11):
- The search covers the whole web, not only the company's site: `source_url` may be any page
  (directory, press, trade fair...); the `url` of the CSV is only a hint. Test 1 is changed to cite
  a page of another site.
- **D1** option 1: a source page that cannot be fetched (login wall, page rendered in JS, error)
  keeps no address; the AI address is never trusted without its page.
- **gate.tests 5a: validated** ("implémente", 2026-12-11T16:06:06+01:00). Frozen sha256:
  test_leads_prospection_find_email.py 174481342300a9c7e140e301ea34ad002ab717cbd73a62f050d72784d8af408a,
  fakes.py b4b358a7ca7e52f7f212a05c0bd523f51e6d8d7294c1dcd8fb0c837f6f0af030,
  conftest.py 4390820cb7e4af8f8ffcb9dba1cfabc746f384e41ee04e9ef31116d840a19e7c.

gate.code 5a, decisions of the developer (2026-12-14T16:39:30+01:00), review section "Slice 5a":
- **D1** option 1 (W1): at the first failed search, the searches not started yet are skipped; the
  running ones end and keep their checkpoints, then the error is raised.
- **D2** option 2 (W2): no overall time limit on the search phase, accepted. C item: with a very
  slow OpenAI (up to 15 min for 50 searches) the push deadline and the lease can be exceeded and
  a redelivery can overlap the running job.
- **D3** option 1 (W3): an alert reason of its own for an AI configuration error
  (`email/alert.py`), in 5b with its error tests. 5b also moves the address check duplicated in
  `find_email.py` and `prospect_leads.py` to one shared module.
- D1 correction applied and shown to the developer.
- **gate.code 5a: validated** ("5a validé", 2026-12-15T22:02:03+01:00), committed as 92da441 on request. The comment proposed on `leads[first - 1 : ...]` was not asked for: not added.

## Units, slice 5b

Precisions (B, orchestrator), from the contract of slice 5 and the gate.code 5a decisions:
- Page fetcher: `HttpxPageFetcher` in `core/web_page.py` replaces the 5a placeholder in
  `get_page_fetcher()`. `source_url` is untrusted: http(s) only; every resolved IP must be public
  (no private, loopback, link-local, multicast, reserved or metadata address), checked again on
  each redirect, 3 redirects at most; 2 MB and 10 s limits; any refusal or error answers None
  (address not kept, batch goes on). HTML is read as text for the address extraction. No
  connection pinning to the checked IP (D6 refused). DNS resolution goes through one function the
  tests can replace; tests never use the network.
- OpenAI errors in the job (contract table): transient (429, 5xx, timeout) retried by the job,
  then 503, file `running`, no email sent before the searches end, checkpoints of the searches
  done kept; invalid output after one corrective call: that row has no email, batch goes on;
  request or configuration error (400, 401, 403, 404, 422, `OPENAI_API_KEY` or the MEDIUM model
  missing): file `failed`, `index` unchanged, nothing sent, admin alert with the new reason
  `AlertReason.AI_CONFIG` (French text naming OpenAI, not Resend). A batch with no row to search
  never needs the OpenAI settings.
- Address check: the 2b rule moves to one shared function in the existing `app/email/address.py` (next to `normalize_address`), imported by
  the job and the agent; behavior unchanged.
- 429 `insufficient_quota`: a request error (decision of 2026-12-16 below).

| id | owner | produces | files (incl. shared) | depends_on | acceptance | frozen tests |
|---|---|---|---|---|---|---|
| test.failures | test | acceptance suite 5b and its fakes | tests/acceptance/test_leads_prospection_find_email_failures.py (new); tests/fakes.py and conftest.py append only, diff shown before freezing | gate.code 5a gates | red for the right reason, twice | - |
| gate.tests 5b | HUMAN | - | - | test.failures needs | explicit "implémente" | - |
| async.failures_in_job | async | AI_CONFIG alert reason, shared address check, job stop on AI configuration error | email/alert.py, email/address.py, email/__init__.py, async_jobs/prospect_leads.py | gate.tests 5b gates | its share green | failures |
| ai.page_fetcher | ai | httpx fetcher with URL safety; agent uses the shared address check | core/web_page.py, async_jobs/agents/find_email.py | async.failures_in_job needs (email/address.py) | all frozen tests green | failures |
| review.crosscut 5b | review | report section 5b | .claude/reviews/leads-prospection.md | observes the build units | report written | - |
| gate.code 5b | HUMAN | - | - | review.crosscut 5b observes | explicit validation | - |

Precisions after test.failures (orchestrator, 2026-12-15):
- AI configuration stop: no row processed, the track file is left as it is (as built in 5a).
- The null result of an invalid output is checkpointed (as built in 5a): a retry pays nothing.
- 2 MB means 2 MiB of bytes read (Content-Length absent or wrong does not matter).
- DNS through `async def resolve(host: str) -> list[str]` of `app.core.web_page`, looked up at
  fetch time (module global); HTTP through httpx's default `AsyncHTTPTransport`; every redirect
  hop resolved and checked before it is requested. IP literals are checked as well.
- The alert of an AI configuration stop names OpenAI and never Resend; it holds the file_id and
  no lead address.
- C (not tested): an unresolvable host (None, like any refusal); the 10 s limit (wall clock);
  missing SMALL / LARGE models or `LLM_TIMEOUT` (not used by this feature).

Rule of the developer (2026-12-16), replaces the "Errors in the job" table of slice 5 and the
D1 of gate.code 5a where they stop or retry the job: **the AI search never stops the job, the
batch or the file.** Finding an address is an extra step: any failure of a search (OpenAI error
of any kind, missing setting, invalid output, page refused) leaves that lead without address and
the batch goes on. Details pending decisions D1 to D3 of slice 5b (orchestrator, same day).

Decisions of the developer on the rule above (2026-12-16T13:44:08+01:00): D1 option 1, D2 option 1, D3 option 1.
Contract of the AI errors, replacing the "Errors in the job" table of slice 5, the 5b precisions
on OpenAI errors and the gate.code 5a D1:
| failure of a search | that lead | the other searches of the batch | the job |
|---|---|---|---|
| transient (429 rate limit, 5xx, timeout, connection), after the SDK retries | no address | go on | goes on, never retried nor 503 for it |
| invalid output after one correction (5a) | no address (checkpointed) | go on | goes on |
| request or configuration error (400, 401, 403, 404, 422, 429 `insufficient_quota`, `OPENAI_API_KEY` or MEDIUM model missing) | no address | **not started** (D2: they would fail the same way; those running end) | goes on; **one admin alert** `AlertReason.AI_CONFIG` (names OpenAI, key or credit, never Resend; file_id, no lead address); a failed alert is logged, never stops |
| page refused or not fetched | no address | go on | goes on |
- **D1**: the job LLM client retries in the SDK: `max_retries` 2 (honoring `retry-after`). The job
  no longer retries LLM errors, so the SDK stays the only retry layer for them (ai skill rule
  kept; the skill's "job: max_retries 0" row does not apply to this feature). A transient failure
  is not checkpointed: a retry of the job for another reason (Resend outage) searches that lead
  again.
- **D3**: a lead whose search failed is processed (tracked with an empty email, counted in the
  50, index moves on) and never searched again (C).
- `429 insufficient_quota` is a request error (D2), not transient.
- Units 5b updated: ai.page_fetcher also writes `llm/__init__.py` (job `max_retries` 2) and
  `llm/client.py` (`insufficient_quota` mapped to `LLMRequestError`); async.failures_in_job
  catches the search errors in the job (no stop of the file for them), skips the remaining
  searches after a request error and sends the AI_CONFIG alert once per delivery attempt.

Precisions after the rewrite of TestOpenAIFailures (orchestrator, 2026-12-16):
- Searches start in CSV order, 10 at a time; after a request or configuration error, a search
  waiting for a slot never starts.
- Test 2 (an outage passing on the 2nd try) is green on the 5a code because the job retried the
  delivery; once the job no longer retries LLM errors, only the SDK retry (D1) keeps it green.
- C (not tested): `insufficient_quota` may be retried by the SDK up to 2 times per running search
  before it reaches the job (refused requests, very likely not billed); a second AI alert when a
  delivery is retried for another reason (Resend outage); timeout and connection errors (same
  path as 429 / 5xx).
- **gate.tests 5b: validated** ("implémente", 2026-12-16T16:19:28+01:00); the proposed comment on `searched(BETA) == 3`
  was not asked for: not added. Frozen sha256:
  test_leads_prospection_find_email_failures.py 52cf8fb9ff80beb981254a582d0938612536b01e4be8258e24e57aa3ab43e539,
  fakes.py c838b631c2f9d7788a095e553bfcab5c317431d2dfec6bb40f6f4597a86c0271,
  conftest.py 59d426ea8c2542813f1180c3b918a59298734d0b6f0e180f2395279668a46837.
- Units 5b split for parallelism: ai.llm_retry (llm/__init__.py job max_retries 2; llm/client.py
  insufficient_quota as LLMRequestError) runs with async.failures_in_job; ai.page_fetcher
  (core/web_page.py, agents/find_email.py using the shared address check) needs both.

gate.code 5b, decisions of the developer (2026-12-16T16:47:45+01:00), review section "Slice 5b":
- **D1** option 2 (blocking finding 1): httpx and httpcore keep logging at INFO, the URLs of the
  fetched pages (and the OpenAI API URL) included. Explicit exception of the developer to the
  "never a source URL in the logs" line of the slice 5 contract and to the CLAUDE.md logging rule.
- **D2** option 2 (W4): no time budget on the search phase. C item restated: with the SDK retries
  (D1 of 5b) the worst case is about 45 min for 50 searches, beyond the 15 min lease and the
  10 min push deadline; a redelivery can then overlap the running job.
- **D3** option 1 (W3): the job catches only the AI errors of a search (transient: lead without
  address; refused or not configured: same, plus waiting searches skipped and one alert). Any
  other error (Firestore on a checkpoint...) propagates as before: transient, the job is retried.
  To keep `app.llm` out of the handler, `find_email` exposes the two search error types.
- Minor corrections, not refused: IDN (check and resolve the host httpx connects to,
  `raw_host`); `accept-encoding: identity` on page fetches; `llm/errors.py` docstring; the
  private alias `_is_valid_address` removed and its technical test moved to tests/email/; the
  refusal catch narrowed to the refused-search type (info 8).
- Order: ai.fix_5b (find_email exposes the error types; web_page.py IDN and identity;
  llm/errors.py docstring), then async.fix_5b (prospect_leads.py catch; alias; test move).

gate.code 5b: validated by the developer (2026-12-16T20:14:10+01:00) after the corrections
(343 passed twice, frozen tests unchanged). Feature complete: slices 1 to 5b delivered.
