# leads-prospection, slice 1: cross-cutting review

Scope: branch `feature/leads-prospection`, uncommitted working tree against `71e0a60`, `backend/`
only, untracked files included. Units: async.payload, api.launch, async.publish,
orchestrator.mount, with the frozen tests.
Run: `python -m pytest` 6 passed, twice. Acceptance file hash equals the frozen one.

## Read first

1. [services.py:25-31](../../backend/src/app/routers/leads/services.py#L25-L31): every publish
   error means `failed`, even when the message may still be delivered (finding 1). The only place
   where a launch can produce two live jobs.
2. [services.py:34-56](../../backend/src/app/routers/leads/services.py#L34-L56): decides 202 or
   409. The `completed` and simultaneous first launch branches have no test.
3. [services.py:59-69](../../backend/src/app/routers/leads/services.py#L59-L69): what a relaunch
   writes; the choices you validated (dates, index) rest on line 67, untested.
4. [services.py:11](../../backend/src/app/routers/leads/services.py#L11): import that breaks app
   startup in slice 2 (finding 2).
5. [conftest.py:46-63](../../backend/tests/conftest.py#L46-L63): what the six tests replace.
   The fake publisher answers at once, so no timeout is exercised.

The rest (models, enums, payload, main.py) is declarative; a skim is enough.

## Behaviors no frozen test covers

"Mutated" = I broke it in a scratch copy and all 6 tests stayed green.

- `completed` file gets 409 (mutated: relaunch allowed).
- Two simultaneous first launches: `AlreadyExists` gives 409 (mutated: not caught). The C item
  excludes simultaneous *relaunches* only, so this one is in nobody's list.
- Relaunch keeps `created_at` (mutated: reset) and changes `updated_at` (mutated: not written).
- Relaunch keeps an index other than 1 (mutated: forced to 1); tests only see index 1.
- Each launch has a new `job_id` (mutated: `job_id = file_id`).
- `job_type` / `job_id` message attributes (mutated: dropped); the spy does not record them.
- Publish error still reaches the caller if marking failed also fails (mutated: it raises).
- The stored write precedes the publish; publish timeout; cancellation; empty or missing `file_id`.

By reading, the current code handles each of these correctly, except the timeout (finding 1).

## Severity counts

**0 blocking, 2 warning, 5 info. Score: 89/100.**

## Findings

### 1. Publish timeout, then relaunch: two jobs
Location: `backend/src/app/routers/leads/services.py:28` (timeout in `gcp/pub_sub.py`)
Severity: warning
Description: the wrapper stops waiting after 30 s, but the SDK keeps sending: its future cannot be
cancelled and its retry deadline is 600 s. The caller gets 500 and the file is `failed` while the
job may still arrive. Reproduced with a publisher that never confirms: two calls, both 500, two
messages handed over. No harm in slice 1, and the code follows the contract ("publish fails:
failed, launched again at once"). From slice 2, two jobs with different `job_id`s can send the same
leads, and neither a `job_runs/{job_id}` marker nor a simple check of the file status stops them.
Suggestion: no change here. Add a row to the slice 3/4 contract: two live jobs for one file never
email an address twice nor exceed 50 rows that day, and state what a job does when its file is
`failed`. The planned lease serializes the jobs; it does not by itself prevent the second batch.

### 2. JobMessage in `routers/handler` makes an import cycle in slice 2
Location: `backend/src/app/routers/leads/services.py:11`
Severity: warning
Description: no failure today. I simulated the layout of the async skill (registry in
`async_jobs/__init__.py`, worker routes in `routers/handler/__init__.py`): `import app.main` fails
with `ImportError: cannot import name 'HANDLERS' from partially initialized module`. Path: leads
services, `async_jobs.payloads`, registry, handler, `routers.handler.modelsIn`, worker routes,
registry again. It also makes the service import the registry indirectly, which the async skill forbids.
Suggestion: before slice 2, move `JobMessage` to `globals/job_message.py` and update this import
(simulated: app starts). Declare it in the slice 2 file list and update the skill. If services
must not load handlers at all, the registry must also leave `async_jobs/__init__.py`.

### 3. File left `running` with no job
Location: `backend/src/app/routers/leads/services.py:25-31`
Severity: info
Description: `except Exception` does not catch `CancelledError`. A client disconnect does not
cancel this handler (no `BaseHTTPMiddleware`); a forced shutdown or a killed process can. If
cancelled while awaiting confirmation, the message is already queued (reproduced: 1 message,
`running`), so leaving `running` is right and marking `failed` would cause finding 1. The bad
window is a stop between the Firestore write and the queueing, or a kill before the buffer is
sent: 409 until the 4-day rule of slice 4. A Firestore write that succeeds but whose reply is lost
has the same result (SDK retries, gets `AlreadyExists`, 409); that is a C item.
Suggestion: keep `except Exception`. Until slice 4, the recovery is editing the document by hand.

### 4. Google exception reached through `app.gcp.firestore`
Location: `backend/src/app/routers/leads/services.py:8`
Severity: info
Description: respects the letter of the rule (no SDK import outside `gcp/`), and the wrapper
documents `AlreadyExists`. But it uses a name the module happens to import, not one it exports: an
import cleanup in `firestore.py` would break app startup (visible at once, not silent).
Suggestion: export `AlreadyExists` from `app/gcp/__init__.py` and import it from there.

### 5. `file_id` accepts ids Firestore refuses; 500 text incomplete
Location: `backend/src/app/routers/leads/modelsIn.py:11`, `routers/leads/__init__.py:23`
Severity: info
Description: `__x__` and ids over 1500 bytes pass validation (checked), where Firestore documents
them as invalid: the caller would get 500 instead of 422. Nothing would be published, and no
realistic Drive id has this form. The 500 description ("could not be published") is also wrong for
this and for any Firestore error.
Suggestion: add `max_length=128`; ignore `__x__` (pydantic's default regex has no lookahead, so it
needs a validator). Reword: "The launch could not be registered or published". The first is a
contract change; the pattern is duplicated in `payloads/prospect_leads.py:7`, change both.

### 6. Bare `.venv/bin/pytest` cannot import `tests`
Location: `backend/pytest.ini:2`
Severity: info
Description: reproduced (`ModuleNotFoundError: No module named 'tests'`); only `python -m pytest`
puts `backend/` on the path. Fails loudly, but is the command most people and IDEs run.
Suggestion: `pythonpath = . src` (verified in a copy: 6 passed). `pytest.ini` is not frozen.

### 7. `update_document` result ignored
Location: `backend/src/app/routers/leads/services.py:64`
Severity: info
Description: it returns `False` when the document has disappeared; a relaunch then publishes a job
for a file with no document. Deletion by hand is a C item, hence info.
Suggestion: have the slice 2 handler treat a missing document as a functional failure.

## Checked, no finding

- Logs: no secret and no personal data. The slice logs the Drive `file_id` and the error type; the
  wrappers log the document id, topic and attribute names. Wrapper error traces contain Google error text,
  not the message body. 422 echoes the input to its caller only; 500 has a generic body.
- Contract: status codes, envelope, document fields, order of write then publish, payload of ids
  only, no Drive or email call. Relative imports, dependencies approved, no new setting needed.

## Not obtained, not run

- Lint and typecheck are not configured. No emulator or real GCP: Firestore's refusal of `__x__`,
  the SDK retries and the process-kill window come from documentation and SDK source, not a run.
- The red run of the frozen tests, not available to this review.

Nothing was blocked, no code was modified.

---

# Slice 2a, receive: cross-cutting review

Scope: branch `feature/leads-prospection`, uncommitted working tree against `dee9ec5`,
`backend/src` and `requirements.txt`, untracked files included. Units: async.drive_error,
async.receive, orchestrator.mount_handler.
Run: `python -m pytest`, 21 passed, twice. Both acceptance files match their frozen hashes. The
points below were run from a throwaway copy of `backend/`, on the suite's fakes.

## Read first

1. [prospect_leads.py:116-137](../../backend/src/app/async_jobs/prospect_leads.py#L116-L137): the
   CSV reading. A badly quoted file is accepted with lost rows (findings 1 and 2).
2. [prospect_leads.py:66-93](../../backend/src/app/async_jobs/prospect_leads.py#L66-L93): what is
   ignored, refused, retried, and in which order. 2b adds the sending here.
3. [prospect_leads.py:140-160](../../backend/src/app/async_jobs/prospect_leads.py#L140-L160): the
   two writes. `failed` is written without re-reading the status (finding 5).
4. [prospect_leads.py:163-169](../../backend/src/app/async_jobs/prospect_leads.py#L163-L169): the
   reason of a refusal is returned to the broker, and recorded nowhere (finding 3).
5. [handler/services.py:14-41](../../backend/src/app/routers/handler/services.py#L14-L41): what
   gets 200 or 503.

The models, enum, registry, `main.py` and `gcp/__init__.py` are declarative; a skim is enough.

## Points no frozen test covers, as run

"Mutated" = I broke it in the copy and all 21 tests stayed green.

| Point | Observed |
|---|---|
| completed file (mutated) | 200 `{file_id}`, 0 download, no document changed or created |
| non-UTF-8, Latin-1 and UTF-16 (mutated) | 200 `FunctionalJobError`, file `failed` |
| semicolon (mutated) | 200 `FunctionalJobError`, "Missing column(s): email, denomination. Provide a comma separated CSV file" |
| 403 quota | file `failed`, 1 job attempt. For `userRateLimitExceeded` the Google SDK itself makes 4 requests inside that attempt; for `downloadQuotaExceeded`, 1 |
| CSV data in logs, answers, tracebacks (mutated: rows logged) | a marker placed in 12 CSV variants (refused and accepted) never appears, every logger open at level 1; same with a failing `failed` write, tracebacks logged |
| error type and message (mutated) | `FunctionalJobError` and a fixed text for every refusal |
| redelivered or ignored | `data {file_id}` only |
| `failed` write fails | 3 attempts, 503, file still `running` |
| marker write fails | 3 attempts, 503 |
| simultaneous duplicate (mutated) | both 200 with the count, 2 downloads, one marker |
| fields changed by `failed` | `status` and `updated_at` only |
| unreadable bodies, both routes | 17 bodies, each sent three ways, plus broken base64 and envelopes: every unreadable one gets 200; an empty `job_id` gets 503 (finding 10) |
| importing the leads service | loads `async_jobs` and `payloads` only: no handler, no registry |
| empty file (Drive answers 416) | 200 `FunctionalJobError` |
| routes in the OpenAPI schema | absent |

## Severity counts

**0 blocking, 5 warning, 6 info. Score: 79/100.**

## Findings

### 1. A stray or unclosed quote swallows rows silently
Location: `backend/src/app/async_jobs/prospect_leads.py:123`
Severity: warning. **Wrong count now; real harm from 2b (leak, leads lost).**
Description: the csv parser is not strict. With `"Alpha,a@a` then `Beta,b@b` and `"Gamma,c@c`, the
job answers success with 1 lead, whose `denomination` is `Alpha,a@a\nBeta,b@b\nGamma` and whose
email is `c@c`. An unclosed quote alone gives 1 lead out of 3, holding the rest of the file. From
2b, an email using `denomination` would send other leads' data to Gamma, and Alpha and Beta get
nothing. No error is raised unless a field exceeds 131072 characters.
Suggestion: `csv.DictReader(..., strict=True)`. Run in the copy: both files become
`FunctionalJobError`, `""` escapes, inner quotes and multi-line cells still parse, 21 tests green.
Behavior change: `"Alpha" x,a@a`, accepted today, is refused too.

### 2. Rows with too many or too few cells, and duplicate columns, are accepted
Location: `backend/src/app/async_jobs/prospect_leads.py:125`
Severity: warning. **No harm now; real harm in a later slice (2b).**
Description: an unquoted comma shifts the row: `Alpha,Sarl,a@a` under `denomination,email` gives
email `Sarl`, and `a@a` is dropped. A short row reads its missing cells as null. With `email` twice in
the header, the last one wins. `strict=True` does not catch these.
Suggestion: decide in the 2b contract. Proposed: refuse the file when a row has a non-empty cell
beyond the header (`row.get(None)`) or when an expected column appears twice; keep short rows.
Refusing after the header check costs one test per rule.

### 3. The reason of a refusal is never visible
Location: `backend/src/app/async_jobs/prospect_leads.py:163-165`
Severity: warning. **Real inconvenience now.**
Description: the "clear message" exists only in the answer, and Pub/Sub discards it. The log says
`Job failed, no retry`, `error_type: FunctionalJobError`, with no reason and no file id; `raw_leads`
stores none. For a Drive refusal the DriveClient log gives the cause. For a missing column or a wrong
encoding, nobody can learn why the file is `failed`. It also makes choices (b) and (f) harmless only
on paper: their messages are read by no one.
Suggestion: add `"reason": message` to the log fields of `_failed`; these texts are constants with
column names only, so no CSV data.

### 4. One delivery can last longer than the broker waits
Location: `backend/src/app/async_jobs/prospect_leads.py:66-68`, `gcp/drive.py:53`
Severity: warning. **Harmless now; matters in a later slice (2b, 4).**
Description: two retry layers multiply. With Drive timing out, one delivery made 12 HTTP requests
(3 job attempts x 4 of the SDK, measured), each allowed 60 s: up to 12 min plus waits. Documented
limits: 10 min for a Pub/Sub acknowledgement, 5 min for a default Cloud Run request. Past them the message is
redelivered while the first run may continue; two runs of one job then overlap, and the marker does
not prevent it (simultaneous duplicate above: both run).
Suggestion: no change for 2a. In the slice 4 contract, size the lease for the longest run; if needed
bound the job with `max_time`, or let its download use no SDK retry.

### 5. An old message acts on a relaunched file
Location: `backend/src/app/async_jobs/prospect_leads.py:87-89,140-149`
Severity: warning. **Harmless now; matters in a later slice (4).** Covers choice (j).
Description: two cases, both run. (1) J1 fails, the file is relaunched (J2), J1 is redelivered: it
runs, since a failure leaves no marker and the file is `running` again. (2) Two deliveries of J1
overlap, one fails the file, it is relaunched, then the slower one writes `failed` over J2's
`running`: J2 is then ignored. Today the user just relaunches. From slice 4, `failed` could be
written over a file being sent.
Suggestion: no change for 2a. A failed marker would fix (1) only. Slice 4: write `failed` under the
lease after re-reading the status, and add an acceptance test for (2). For (1), the slice 3 claims
and the slice 4 daily cap prevent the harm, if both are enforced per file and not per job.

### 6. Column names: exact match
Location: `backend/src/app/async_jobs/prospect_leads.py:132`
Severity: info. **Cosmetic for required columns; small loss in a later slice for the others.** Choice (b).
Description: `denomination, email` (space) and `Email` are refused: safe, but "Missing column(s):
email" is puzzling for a column the user sees. An optional `Responsable` is silently read as null
and would be lost from the track file.
Suggestion: keep it, or normalize with `strip().lower()`; state the choice in the contract.

### 7. A row of only commas is a lead
Location: `backend/src/app/async_jobs/prospect_leads.py:125`
Severity: info. **No harm now; cost in a later slice (4, 5).** Choice (c).
Description: `,` rows, typical at the end of spreadsheet exports, are counted; blank lines are not.
Later they use the 50 rows of a day, and slice 5 would pay an AI search for nothing.
Suggestion: decide in 2b: a row with no value in any expected field is skipped, or recorded without
search. Do not change the numbering after slice 4: `index` depends on it.

### 8. A header-only file stays running
Location: `backend/src/app/async_jobs/prospect_leads.py:91-93`
Severity: info. **No harm now; to settle in a later slice (2b or 4).** Choice (d).
Description: success with 0 leads, then a relaunch gets 409 (run). Consistent with the contract.
Suggestion: state in the contract that "no row left" sets `completed`, 0 leads included.

### 9. A refused download is logged as ERROR with a traceback
Location: `backend/src/app/gcp/drive.py:256`
Severity: info. **Cosmetic.** Choice (k).
Description: a user mistake (404, 403) gives one ERROR with a traceback, after SDK warnings. Content:
file id, request URL, Google's reason and message. No token, no CSV content. Error Reporting will
list each refused file as an incident. Simultaneous duplicates likewise give one ERROR for the
expected `AlreadyExists`, from the existing Firestore wrapper.
Suggestion: optional: log 403 and 404 as WARNING without `exc_info`.

### 10. `job_id` not validated: 503 instead of 200
Location: `backend/src/app/globals/job_message.py:28`
Severity: info. **Cosmetic: only a hand-made message can trigger it.**
Description: `job_id: ""` gets 503 and is redelivered until it expires (run). `a/b` passes on the
fake, but the real SDK raises `ValueError` for it (run, no network), so it would be 503 as well.
Suggestion: `Field(min_length=1, pattern=r"^[A-Za-z0-9_-]+$")`; it then becomes `InvalidJobMessage`.

### 11. Status update written twice
Location: `backend/src/app/async_jobs/prospect_leads.py:140-149`, `routers/leads/services.py:59-69`
Severity: info. **Cosmetic now.** Choice (h).
Description: same update in both files, one through `model_validate`, the other through
`model_copy`, which skips validation (harmless here, both values are typed). Slice 4 adds fields and
the lease to this write, which is when two copies can diverge.
Suggestion: share one function when slice 4 touches it, not now.

## Choices judged without finding

- (a) Invalid payload, 200 `ValidationError`: right, retrying is useless; the answer holds no input.
- (e) Findings 1 and 2.
- (f) One message for all Drive refusals: acceptable and it does not expose which case applies; the
  DriveClient log does. Useful to the user only once finding 3 is settled.
- (g) `logger=None`: right, the default backoff log prints the error's message. Intermediate failures
  are still logged by the wrappers; an error outside them (damaged document, bug) is reduced to its
  type after 3 attempts, without a traceback.
- (i) Nine fields parsed though only counted: 2b uses them, no harm.
- Broad `Exception` in the backoff decorator: the contract makes every non-functional error transient.

Also checked: relative imports, SDK imports inside `gcp/` only, collection names from the enum,
payload of ids only, models on write and read, backoff 2.2.1 approved and installed, no new setting
needed, in-code docs match the behavior apart from finding 1 ("not a valid CSV" is not always refused).

## Not obtained, not run

- Lint and typecheck are not configured.
- No real Drive, Firestore, Pub/Sub or Cloud Run, and no emulator: the broker limits of finding 4 and
  a true concurrent write come from documentation and reading. Simultaneous deliveries were run with asyncio on
  the fakes, in one process.
- The red run of the frozen tests, not available to this review. Acceptance tests not reviewed.

Nothing was blocked, no code was modified.
