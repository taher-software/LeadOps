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
| 2 send | the job reads the CSV and emails at most 50 leads | 1 |
| 3 track | the track file is on Drive; an address never gets two emails | 2 |
| 4 continue | next working day, one job at a time, resume after a failure, relaunch rules | 3 |
| 5 find email | the AI finds the missing addresses | 4 |

No real sending before the end of slice 4.

## Estimate

2026-11-30: about 13 h (agents: 5 h, developer reviews: 8 h). Not counted: production deployment
and GCP setup.

2026-12-01, at gate.code of slice 1: about 12 h (agents: 4.5 h, developer reviews: 7.5 h).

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
- A source CSV with a `sent`, `interested` or `validated` column, or an unknown file, fails for
  good. Sender configuration errors stop the batch, recognised by name in 400 as in 422.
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
