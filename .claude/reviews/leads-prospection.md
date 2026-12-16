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

# Slice 2b, send: cross-cutting review

Scope: branch `feature/leads-prospection`, uncommitted working tree against `249958e`, `backend/`
only, untracked files included. Units: async.email (`app/email/**`, `core/config.py`,
`.env.example`, `requirements.txt`) and async.send (`async_jobs/prospect_leads.py`), with the
frozen tests and the 10 technical tests of `tests/email/`.
Run: `pytest` 67 passed. The six frozen hashes listed in the BOM (send, receive, launch,
conftest, fakes, pytest.ini) match the files.

## Read first

1. [prospect_leads.py:136-138](../../backend/src/app/async_jobs/prospect_leads.py#L136-L138):
   progress written before the marker; a failed marker write makes one message send two batches
   (finding 1).
2. [invitation.py:44-85](../../backend/src/app/email/invitation.py#L44-L85): the token is signed
   with the start of the UTC day; on another UTC day the same key carries another body (finding 2).
3. [resend_sender.py:46-60](../../backend/src/app/email/resend_sender.py#L46-L60): the
   classification that decides "next row", "file failed" or "retry". Matches the contract.
4. [prospect_leads.py:124-141](../../backend/src/app/async_jobs/prospect_leads.py#L124-L141): the
   batch loop, 50 sequential sends with no pacing (finding 3).
5. [prospect_leads.py:188-192](../../backend/src/app/async_jobs/prospect_leads.py#L188-L192): the
   address check, applied literally (finding 4).

The rest (`address.py`, `errors.py`, `sender.py`, settings, `.env.example`) is short and declarative.

## Behaviors no frozen test covers

"Mutated" = I broke it in a scratch copy and all 67 tests stayed green.

- The SDK call runs in a worker thread (mutated: called directly on the event loop).
- Resend errors are not chained into the app errors (mutated: `from e` instead of `from None`).
- `completed` when exactly the last row is reached: a file whose length is `index + 49`, e.g. 51
  rows at index 1 (mutated: `>=` instead of `>`, which would complete a file with row 51 unsent).
  The code is right; only 3, 60 and 0-row files are tested.
- The token timestamp is stable across a retry (mutated: current second); the tests run within
  one second.
- The order progress, then marker (mutated: swapped): no test makes a Firestore write fail there.

Covered, as checked by mutation: 409 transient, each listed configuration type, 403 as
configuration, the forbidden characters, the `.` check, lower-casing, the derived nonce, `failed`
on a configuration error.

## Severity counts

blocking 0 · warning 3 · info 3. Score: 88.

## Findings

### 1. A failed marker write sends the next batch on the retry

Location:    backend/src/app/async_jobs/prospect_leads.py:136-138
Severity:    warning
Description: `_save_progress` moves `index` to 51, then `_mark_done` fails (transient Firestore
             error). Backoff retries the same job: the marker is absent, the file is `running` at
             51, so rows 51 to 100 are sent by the same message. Up to 150 rows over the 3
             attempts, more if the 503 is redelivered and the write keeps failing. No address is
             emailed twice, but the "50 rows per working day" decision is broken and the job is not
             idempotent on `job_id`. The order follows the contract (step 6 then 7); the reverse
             order is not safe either (marker stored, progress lost: the redelivery is ignored and
             the batch is redone the next day). The wrapper has no batch or transaction write.
             Not blocking: the trigger is a write failure right after a successful write, and the
             slice 4 cap (`batch_date`, `rows_today`) would bound it.
Suggestion:  make the progress write carry the job: add `last_job_id` to `RawLeads`, written in
             the same `update_document` as `index` and `status`, and treat
             `raw_leads.last_job_id == job.job_id` as done in step 1. One write, atomic, no new
             wrapper method. It changes the stored model: a contract point for the developer, to
             settle now or with the slice 4 cap.

### 2. Same key, different body on another UTC day: 409 loop, then a second email

Location:    backend/src/app/email/invitation.py:72-85 (token), resend_sender.py:58-60 (409 transient)
Severity:    warning
Description: build point 1. The body depends on the address and the UTC day. Within 24 h of a
             first send, a send of the same address on another UTC day reuses the key with another
             body: Resend answers 409 `invalid_idempotent_request`, which the contract makes
             transient. Example: configuration error at 09:00 (Tunis) on day D after rows 1 to 10
             were accepted; fixed and relaunched at 08:00 on D+1 (23 h later). Rows 1 to 10 get
             409, the batch stops at row 1 on each of the 3 attempts, 503, Pub/Sub redelivers; about
             one hour later the keys expire and rows 1 to 10 get a second email. So the C item
             "rows sent before a configuration error are sent again after more than 24 h" really
             applies as soon as the relaunch is on another UTC day, and the file is stuck in 503
             until the key expires. Same mechanism for a retry or redelivery that crosses 00:00
             UTC (01:00 Tunis), i.e. an outage of 16 h or more after a 09:00 run. The BOM text
             ("the HTML depends on the address only") no longer matches the code; the module
             docstring does.
             Fixing the timestamp to the launch instead would break the 90-day token validity on
             long files, so the day anchor itself is a reasonable choice.
Suggestion:  classify 409 `invalid_idempotent_request` as "already accepted": the key proves
             Resend accepted an email for this address in the last 24 h, so count it as sent and
             go on; keep `concurrent_idempotent_requests` (409) transient. Contract change (step 5
             lists 409 as transient), for the developer. Otherwise record in the BOM that the C
             item's window is "another UTC day", not "more than 24 h". Slice 3 (track file)
             removes the second email in both cases, not the 503 loop.

### 3. 50 sends back to back with no pacing against the Resend rate limit

Location:    backend/src/app/async_jobs/prospect_leads.py:127-129
Severity:    warning
Description: the batch sends 50 emails in sequence as fast as the API answers. Resend documents a
             per-team request rate limit (2 requests per second by default at the time of
             writing; not verified against the account). A 429 is transient: the whole batch is
             retried from row 1, and the replays of the rows already accepted are requests too, so
             each attempt hits the limit sooner; 3 attempts, then 503 and redelivery. On the
             normal path, the batch can fail every day without any outage. The fake answers at
             once, so no test can show it. It also lengthens one delivery (slice 2a finding 4,
             planned for slice 4).
Suggestion:  pace the sends in `_send_invitation`'s loop to the account's limit (e.g.
             `await asyncio.sleep(0.5)` between two real sends, the interval as a setting), or
             wrap `ResendEmailSender.send` with a small limiter. Check the account's actual limit
             before slice 4 opens real sending.

### 4. Address check applied literally

Location:    backend/src/app/async_jobs/prospect_leads.py:188-192
Severity:    info
Description: build point 2. `@example.tn`, `a@.tn`, `a@b.` and an inner tab or newline pass the
             check. They are sent to Resend, which answers a validation error: `EmailRefusedError`,
             counted in `not_sent`, next row. Harmless as long as Resend does not answer such an
             address with a type listed as configuration (`invalid_parameter` is generic; not
             verifiable offline). If it did, one bad cell would mark the file `failed` on every
             relaunch.
Suggestion:  add a non-empty local part and a domain that neither starts nor ends with `.`, and
             use `str.split()`-style whitespace instead of `" "` only. Two lines, still the
             "simple check" of B1. Before slice 4, confirm with one real call which error type
             Resend gives an invalid recipient.

### 5. `resend.api_key` is module state, written by each worker thread

Location:    backend/src/app/email/resend_sender.py:109-113
Severity:    info
Description: the key is set on the SDK module at each send from a worker thread. With a single
             key this is harmless; two senders with different keys (tests, a second account)
             would race on it.
Suggestion:  set it once in `ResendEmailSender.__init__` (or in `get_email_sender`) and document
             that the SDK holds one key per process.

### 6. BOM wording of the token and the C item

Location:    .claude/specs/leads-prospection.md, slice 2b contract ("The HTML depends on the
             address only") and C list ("if more than 24 h passed")
Severity:    info
Description: both statements are wider than the code: the body depends on the UTC day too, and
             the duplicate window starts on the next UTC day (finding 2).
Suggestion:  update the two sentences when finding 2 is settled.

## Build points raised, assessed

1. UTC-day timestamp: needed for a same-day retry; the risk is real but narrower than "a retry
   crosses midnight": see finding 2, which also covers the relaunch case.
2. Literal address check: finding 4, info.
3. Progress before marker: finding 1, warning.
4. Rows resent after a relaunch: the known C item; its window is wider than written (finding 2).
   Rows sent before a configuration error stay counted nowhere, as the contract says (`index`
   unchanged).

## Checked, no finding

- Secrets and addresses: logs carry job id, type, status, error type, outcome and counts only;
  `raise classified from None` drops the Resend message; the transient `ResendError` is re-raised
  but only its type reaches `_log_giveup` (`logger=None` kept); API key and newsletter secret are
  `SecretStr`; error messages name settings or the status and type, never an address or token.
- Single importer: `resend` is imported in `email/resend_sender.py` only (and in tests).
- Blocking SDK call in `asyncio.to_thread`; SDK default HTTP timeout 30 s per request.
- Idempotency: marker checked first, file status checked, `raw_leads` written once at the end so a
  retry restarts at the same `index`; email key = sha256 of the normalized address, and the nonce
  derived from it, as B2 decided. Redelivery test present.
- Classification vs contract: 401/403 and the seven listed types under 400/422 are configuration;
  other 400/404/413/422 refused; 409, 429, 5xx, unknown, network transient. Missing settings
  (Resend and newsletter) raise `EmailConfigError` before any request. A configuration error marks
  `failed` with `index` unchanged and no marker, so a redelivery is ignored.
- Answer `data {file_id, sent, not_sent}`, counts only; `completed` for a header-only file.
- Settings in `core/config.py` and `.env.example`, optional at startup; `resend 2.56.2` and
  `itsdangerous 2.2.0` match the approved list. No Google SDK outside `gcp/`, collections from the
  enum, Pydantic v2 idioms, no factory vocabulary in the code docs.
- Extending the 2a handler is allowed by the BOM before its first release.

## Not obtained, not run

- Lint and typecheck are not configured.
- No real Resend call: the rate limit (finding 3), the error type for an invalid recipient
  (finding 4) and the 409 behavior (finding 2) come from documentation and reading.
- The red run of the frozen tests is not available to this review. Acceptance and technical tests
  not reviewed for content.

Nothing was blocked, no code was modified.

---

# Slice 3a, track: cross-cutting review

Scope: branch `feature/leads-prospection`, uncommitted work on top of `f380b71` (diff against
`main` + untracked files), limited to slice 3a. Units observed: `async.drive_track`,
`async.track_file`, `async.alert`, `async.track_send`. Inputs: BOM (Contract slice 3, Slices
3a/3b, A1 to A4, 3a precisions, name-conflict paragraph, gate.tests 3a), frozen
`tests/acceptance/test_leads_prospection_track.py` and `tests/fakes.py` (sha256 checked: both
match the BOM), suite run here once: **130 passed**.

## Read first

| # | File | Why |
|---|---|---|
| 1 | `backend/src/app/async_jobs/track_file.py:88` (`parse`) | Reads the only record of who was emailed, which is then rewritten in full. One stray `"` merges every following row into a single cell, and the rewrite makes that permanent (finding 1). |
| 2 | `backend/src/app/gcp/drive.py:403` + `async_jobs/prospect_leads.py:195,290-297` | A 403 on update is treated as transient after the emails went out: redelivered for days, with no alert (finding 2). |
| 3 | `backend/src/app/async_jobs/prospect_leads.py:143-201` | Order of read track, send, write track, raw_leads, marker. This order is what makes retries safe. |
| 4 | `backend/src/app/email/alert.py:113-138` | The function must never raise. It is sent once per job. |

Behaviors no frozen test covers: an update refused by Drive (403/404) in the handler; a track
file with an unclosed quote; a create whose answer is lost (duplicate file); the alert itself
failing (only technical tests); the order track write, then `raw_leads`, then the marker on a retry.

## Severity counts

| blocking | warning | info | score |
|---|---|---|---|
| 2 | 1 | 4 | **63** / 100 |

## Findings

| # | Severity | Location | Issue | Suggested fix |
|---|---|---|---|---|
| 1 | blocking | `async_jobs/track_file.py:88` | `csv.DictReader` in its default (non-strict) mode accepts an unclosed quote and reads up to the end of the file as one value. Checked: `a@x.tn,"Hotel Le Palace,yes` followed by 2 rows gives **1** row. Rows `b@`, `c@` are now inside the `denomination` of row 1, and `write(merge(...))` uploads that, so they are gone from the `email` / `sent` columns for good. In 3b they would be emailed again. The cause is a manual edit in a text editor, the path the contract invites (`interested` / `validated` filled by hand). | Pass `strict=True` to `csv.DictReader` (checked: it raises `csv.Error: unexpected end of data` and `',' expected after '"'`, which are already mapped to `TrackFileUnreadable`, so the job stops and alerts without writing). Add a technical test for it. |
| 2 | blocking | `gcp/drive.py:403`, `async_jobs/prospect_leads.py:195` | Drive answers `update` with 403 when the track file is shared to the user as a viewer, or when storage is full (`storageQuotaExceeded`). That 403 is permanent, but it is raised after the batch was sent and retried as transient: 3 attempts, then 503, then Pub/Sub redelivers for up to 7 days by default. Each delivery sends the 50 emails again. Resend drops them only within 24 h of the key, so after that every redelivery is a real duplicate send. No alert, and the file stays `running`. The same file is readable (download OK), so `_read_track` does not catch it. See the diagram below. | (a) Before any send, ask for `files(id, capabilities/canEdit)` in `_find_files` and raise a functional `TrackFileUnreadable`-like error (stop + alert, nothing sent) when `canEdit` is false. (b) On a 403 at the final update, stop as functional (`failed`, `index` unchanged, alert). A relaunch can resend at most 50 emails once, not without limit. Keep 404 transient (point 2 below). |
| 3 | warning | `async_jobs/prospect_leads.py:295` (create path), `gcp/drive.py` `_upload` | Duplicate track file: (i) the SDK's `num_retries` re-sends the create after a 5xx even when Drive had already created the file; (ii) the create succeeds and `_save_progress` fails, and the retry's search might not show the new file yet (Drive search indexing is not guaranteed immediate; not observed here). The next run stops on a name conflict. The outcome is safe by A4 (stop, alert "merge, never delete both"), but it needs a person to fix it. | Accept as designed and record it in the BOM as a C item. To close it: get an id with `files.generateIds` before the create, store it (for example in `raw_leads`), and create with that id. A repeated create then gets a 409 instead of a second file. |
| 4 | info | `gcp/drive.py:257` (`find_file`), BOM Contract slice 3 | The BOM contract still names `find_file(name, folder_id=None) -> str | None`. The code adds `find_files`, which the handler uses, and keeps `find_file`, which returns "the oldest". The developer refused that rule on 2026-12-08. It is only used by technical tests. | Remove `find_file` (and its tests), or keep it but update the BOM contract to `find_files -> list[str]`, so the refused rule cannot come back. |
| 5 | info | `email/alert.py` + `prospect_leads.py:193` | `SENDER_CONFIG` alert goes through the same `EmailSender`. When the key or sender is wrong (the common cause), the alert fails too and is only logged. The BOM accepts this ("the alert itself failing: logged"), but the operator should know. | Say it in `.env.example` / README: for a sender failure, the log `Admin alert not sent` is the signal. No code change in 3a. |
| 6 | info | `async_jobs/track_file.py:151` (`write`) | Opening the track file in a spreadsheet. (a) Formulas: values from the source (`denomination`, `url`, `telephone` such as `+216 ...`) starting with `=`, `+`, `-`, `@` can run as formulas in Excel or Sheets. This adds no new exposure (the source file holds the same values). Escaping them would change the values and break the identity used by `merge` and the phone numbers. (b) Writing without a BOM: Excel shows accents wrongly, and "Save as CSV" writes ANSI, so the next run stops with `TrackFileUnreadable` (safe, alerted). Leading zeros or `+216` changed by a spreadsheet change the identity, so the row is appended again; 3b still matches on `email`. (c) To check on real Drive: "Open with Google Sheets" may create a second file with the same name, which leads to a name conflict. | No code change. Decide and document how to edit the file by hand (Drive "Manage versions" upload, or Excel "CSV UTF-8"). Record (a) as a C item. Mention (c) in the README once checked. |
| 7 | info | `async_jobs/track_file.py:128` (`merge`) | `merge` already implements the 3b rule "not appended twice, `sent` only empty to `yes`". The 3b tests on that rule would be green on the first run, so they cannot "fail for the right reason". | Tell `test.<3b>`: those tests are regression tests. Write them as such, or limit the 3b red tests to "not sent" (already emailed, earlier in batch) and A2. |

### Finding 2, a 403 on update makes repeated sends

```text
 PubSub        handler            Drive               Resend
   |  deliver     |                 |                    |
   |------------->| find + download |                    |
   |              |---------------->| 200 (viewer can read)
   |              | send 50 (key=sha256(addr))           |
   |              |------------------------------------->| 50 sent
   |              | update(track)   |                    |
   |              |---------------->| 403 (viewer / quota)
   |              | backoff x3: same sends -> deduped (<24h), same 403
   |<-- 503 ------|                 |                    |
   |  ... redeliver (push backoff, up to 7 days) ...     |
   |------------->| send 50         |                    |
   |              |------------------------------------->| key older than 24h:
   |              |                 |                    | 50 SENT AGAIN
   |              | update -> 403 -> 503, repeat ...     |
```

### Finding 1, an unclosed quote is rewritten as permanent loss

```text
 operator           Drive (track)              handler
   | edits row 1 in a text editor: `"Hotel Le Palace` (no closing quote)
   |-------------------->|                        |
   |                     |<-- download -----------|
   |                     |   parse(): 1 row (rows 2..n inside `denomination`)
   |                     |<-- update(write(merge)) |  file rewritten: rows 2..n
   |                     |                        |  no longer in email/sent
   |                (3b) next batch: addresses of rows 2..n "never emailed" -> sent again
```

## Build points raised, assessed

1. **Drive 404/403 on track download raises `TrackFileUnreadable`.** Agreed. It is functional
   (stop, alert, nothing sent, file untouched), the same as the source file in 2a. Drive's
   rate-limit 403s (`userRateLimitExceeded`) are retried first inside the SDK, so only one
   that persists stops the file, and a relaunch is enough. No finding.
2. **Drive 404/403 on update is treated as transient; the retry creates a new file.** For
   **404** (file deleted between the search and the write) this is correct: the retry finds no
   file and creates one with this batch only. Losing the history is the human deletion of A4
   (C item). For **403** it is wrong: see finding 2 (blocking).
3. **Upload succeeded but the answer was lost, or `_save_progress` failed: a second file.**
   This is real and lands on the name-conflict stop with its alert. The order itself is right:

```text
 handler           Drive(track)        Firestore            Resend
   | send batch ------------------------------------------>| accepted
   | create/update -->| OK                                  |
   | save raw_leads --------------->| FAILS (transient)     |
   | retry: find + download ->| sees the rows (or not yet: finding 3)
   | send batch again (same keys) ----------------------->| deduped (<24h)
   | merge: same identity, not appended; sent stays yes   |
   | update -->| OK  | save raw_leads -->| OK | marker -->| OK
```

   The track file is written before `raw_leads` and the marker. A retry therefore always reads
   a record that covers what was sent, and the merge does not append a row twice. In 3b, the
   retry will count those addresses in `not_sent`, so its answer under-counts `sent`. The
   answer is not stored, so this is acceptable. Finding 3 (warning).
4. **The alert text is in French.** This is not a finding. It is product content for the French-speaking
   operator, like the invitation. Code, comments and docstrings stay in English. **`merge()`
   already implements the 3b "no double append" rule:** it matches contract step 4. The effect
   on the 3b tests is finding 7.

## Checked, no finding

- **No lead address in logs or alerts.** Drive logs folder id + count (`_find_files`) and file
  id + size (`_update`). The handler logs job id, type, error type and counts. The alert logs
  job id, file id, reason and error type. Error messages (`TrackFileUnreadable`,
  `TrackFileConflict`, source refusals) carry column names, counts and file names only. The
  alert `detail` is `str(error)` of those, HTML-escaped. The decode error is raised outside the
  `except` so no part of the file is chained.
- **Alert never raises, sent once per job.** `send_admin_alert` catches everything. Unset
  `ADMIN_EMAIL` gives a warning log. It is called only from `_stop`, after `_mark_failed`: a
  failed `failed` write retries before any alert, and a redelivery sees the file not `running`.
  The key is `sha256("alert:{job_id}")` and the body is deterministic per job, so there is no
  409 for a reused key with a different body. A relaunch is a new job and gets a new alert, as
  intended.
- **Drive query escaping.** `_quote` escapes `\` then `'`, as Drive's query syntax requires.
  The name is a constant and the folder comes from settings. The search is `trashed = false`,
  in one folder, paged (100), ordered by `createdTime`. Same folder as `upload`.
- **The track file is never overwritten on a failure path.** Unreadable, conflict, source
  refused or sender misconfigured all return through `_stop` before `_write_track`. A transient
  error during sending propagates before the write. Writing on an early stop is A2, which is 3b.
- **Contract.** Columns and order, empty missing fields, source extra columns dropped, `sent` =
  `yes` or empty, manual edits kept, file updated in place (same id), UTF-8 without BOM as
  `text/csv`, folder or else root, answer `data {file_id, sent, not_sent}` unchanged. Settings:
  `ADMIN_EMAIL` is in `core/config.py` and `.env.example`, optional. No new dependency. No
  Google SDK outside `gcp/`. No factory vocabulary in the code docs.
- **2a/2b rules kept.** Marker checked first. `raw_leads` written once at the end. Email key and
  pacing unchanged. `EmailConfigError` still stops with `index` unchanged. The 2a/2b frozen
  tests are unchanged (hashes in BOM) and green. A header-only source now reads the track file
  first (and creates a header-only one when none exists). This follows the contract ("before
  the batch") and is harmless.

## Not obtained, not run

- Lint and typecheck are not configured.
- No real Drive or Resend call. The 403 reasons on update, whether Drive search shows a new file
  at once, and the Google Sheets behavior (6c) come from documentation and reading, not from a
  run.
- The red run of the 3a frozen tests is not available to this review. The suite was run once
  here (130 passed); the second run is the build agents' run.

Nothing was blocked, no code was modified.

---

# Slice 3b, no duplicate: cross-cutting review

Scope: branch `feature/leads-prospection`, uncommitted work on top of `8b7e423` (diff against
HEAD + untracked files), limited to slice 3b. Unit observed: `async.no_duplicate`. Files:
`backend/src/app/async_jobs/prospect_leads.py` (changed),
`backend/tests/async_jobs/test_prospect_leads_early_stop.py` (new technical test),
`backend/tests/acceptance/test_leads_prospection_no_duplicate.py` (frozen, read only). Inputs:
BOM (Contract slice 3, 3a decisions, "Slice 3b, no duplicate" incl. D1 option 1, Units slice
3b). Frozen file sha256 checked: `b5b8a185…bf7e`, matches the BOM. `track_file.py` and
`tests/fakes.py` are unchanged. Suite run here once: **156 passed**.

## Read first

| # | File | Why |
|---|---|---|
| 1 | `backend/src/app/async_jobs/prospect_leads.py:169-177, 240-242` (`_on_giveup`, `_BatchInterrupted`) | A2 on an outage writes only the rows of the **last** attempt. In a real outage, attempts 2 and 3 fail on the first row, so the emails sent in attempt 1 are not tracked (finding 1). |
| 2 | `backend/tests/fakes.py:385-393` (`FakeResend.request`) with frozen test 7 | The fake answers a replayed key with 200 even while it is "down". Test 7 is green only because of that (finding 2). |
| 3 | `backend/src/app/async_jobs/prospect_leads.py:221-245` | The send loop: the already-emailed set, pacing, the sender-configuration stop and its write. |

Behaviors no frozen test covers: an outage that also refuses replayed keys (the realistic case:
finding 1); the early-stop write failing (D1, technical test only); an outage on attempt 3 that
starts earlier than on attempt 1; a lead whose own track row is already `yes` (covered indirectly
by test 5).

## Severity counts

| blocking | warning | info | score |
|---|---|---|---|
| 1 | 1 | 1 | **81** / 100 |

## Findings

### 1. On an outage, the rows sent before the retries are not tracked

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:240-242, 169-177; docstring :51, :69-71
Severity:    blocking
Description: The rows given to _on_giveup are the ones of the last attempt only. Every attempt
             starts again from row 1 with the track read from Drive, which the earlier attempts
             did not write. In a real Resend outage, every request is answered 5xx, replayed keys
             included. So attempts 2 and 3 fail on lead 1 with new_rows = [], and the give-up
             uploads the track without leads 1 and 2, which were really emailed in attempt 1.
             This breaks A2 ("the rows processed before the stop are merged and uploaded") on
             the most common shape of an outage. The redelivery then emails 1 and 2 again,
             protected only by the Resend 24 h key (A1, which was meant to be the last resort).
             The docstring at :69-71 says the opposite.
             Checked with a probe outside the repo (Resend answers 500 to every request once
             2 emails were sent): answer 503, Resend sent = [lead01, lead02], calls = [lead01,
             lead02, lead03, lead01, lead01], track file = header only.
Suggestion:  Write the track on every interrupted attempt, not on give-up: in the
             `except Exception` of the loop, `await _write_track_on_stop(job, track_id,
             merge(track_rows, new_rows))` and then re-raise the original error (`raise`).
             Then drop `_BatchInterrupted` and restore the plain give-up log. The next attempt
             reads the rows back and skips the addresses already sent. This also stops the
             retries from requesting leads 1 and 2 again. Lead 3 still gets its 3 attempts
             (2b contract). Cost: at most 3 Drive writes per failed delivery. Update the
             docstring at :51 ("write the track file only at the end") and :69-71.
```

```text
Pub/Sub    Handler(try)        Resend        Drive(track)
  |  deliver  |                   |               |
  |---------->| #1 lead01,lead02 ->| 200, 200      |
  |           | #1 lead03 -------->| 500           |
  |           | #2 lead01 -------->| 500  (outage: replay refused too)
  |           | #3 lead01 -------->| 500           |
  |           | give-up rows = [] ----------------->| header only   ✗ lead01/02 lost
  |<-- 503 ---|                   |               |
  |  redeliver| lead01,lead02 ---->| deduped only if < 24 h
```

### 2. Frozen outage test passes because of the fake, not the real provider

```text
Location:    backend/tests/acceptance/test_leads_prospection_no_duplicate.py:315 with
             backend/tests/fakes.py:385-393
Severity:    warning
Description: `down_after` checks the idempotency replay before the outage, so in the fake a
             retried lead01 or lead02 still gets 200 while "down". Attempt 3 then re-processes
             lead01 and lead02 and fails on lead03, which is why finding 1 does not show up.
             Real Resend in a 5xx outage does not answer replays from its cache. The test is
             frozen, so it cannot be changed by a build agent.
Suggestion:  Raise it to the developer as a test anomaly. Option: add a frozen case where the
             outage refuses every request (as `sender_breaks_after` does with a (500,
             "application_error") error), asserting that the track holds leads 1 and 2 after the
             503. Show it before re-freezing.
```

### 3. Two deliberate departures from the async skill: assessed, acceptable

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:240-242 and :366-372
Severity:    info
Description: (a) `except Exception` in the send loop always re-raises, so backoff still sees
             every transient error and the retry count, the 503 and `raise_on_giveup=False` are
             unchanged. `CancelledError` (BaseException) is not caught. Errors that were retried
             before 3b (any non-`EmailConfigError` error, `FunctionalJobError` included) are
             still retried. (b) `_write_track_on_stop` swallowing everything is D1 option 1,
             logs `error_type` only, and is used in the config stop and in the give-up. Neither
             changes a retry or an answer code. The skill's rule ("no broad except inside") is
             there to prevent swallowed retries, and neither of these swallows one.
Suggestion:  Keep (b). If finding 1 is fixed as suggested, (a) becomes `except Exception:
             await _write_track_on_stop(...); raise`, which is simpler: no wrapper class and no
             `__cause__` unwrapping in the give-up log. Say in a comment why it is broad.
```

## Build points raised, assessed

- **Retries and 503 path.** Same decorator (`Exception`, `max_tries=3`, `raise_on_giveup=False`,
  `logger=None`). The async `on_giveup` is awaited by backoff (checked by the technical test and
  test 7). The answer is None, which the worker route turns into 503. Correct, apart from the
  content of the give-up write (finding 1).
- **2b "3 attempts per address".** Holds: every attempt restarts from row 1, so the failing
  address is requested 3 times (probe: lead03 once and lead01 twice. With finding 1 fixed,
  lead03 would get all 3).
- **Idempotency under redelivery.** The marker is still checked first, and `raw_leads` and the
  marker are still written only after the final track write. A redelivery reads the track and
  skips every `yes` address, with no request at all (test 7, test 5). Duplicates on the
  give-up path are covered by finding 1.
- **Already-emailed set.** `normalize_address` of every `is_sent` row (case and spaces) is the
  same normalization as the send. Addresses are added only on acceptance, so a refused address
  does not block a later lead with the same address. A row skipped as already emailed is merged
  with `sent` empty and never downgrades an existing `yes` (merge rule of 3a).
- **Pacing.** `called` is set only on a real provider call, so a skipped row causes no sleep and
  no sleep happens before the first call. The interval is unchanged.
- **Sender configuration stop.** The failing row is not appended, and the rows before it are
  written, then `_stop` (failed + one alert). This matches the BOM and test 6.
- **No address in logs.** Give-up and early-stop logs carry job fields and `error_type` only.
  The `_BatchInterrupted` message is constant. Its `rows` (addresses) are never logged, because
  backoff's logger is off. Checked by the technical test (`ADDRESS not in caplog.text`).

## Checked, no finding

No new dependency, setting, collection or GCP import. No factory vocabulary in the code docs.
Earlier slices' tests are green. Full type hints on the new functions.

## Not obtained, not run

- Lint and typecheck are not configured.
- The red run of the 3b frozen tests is not available to this review. The suite was run once
  here (156 passed). One probe test was run from the scratchpad, outside the repo, with the
  repo's conftest.
- No real Resend or Drive call. The claim that a Resend 5xx outage refuses replayed keys too is
  an assumption about provider behavior, not a measurement.

Nothing was blocked, no code was modified.

---

# Slice 4a, daily: cross-cutting review

Scope: branch `feature/leads-prospection`, uncommitted work on top of `53b3296` (diff against
HEAD + untracked files), limited to slice 4a. Unit observed: `async.daily`. Files:
`backend/src/app/core/clock.py` (new), `backend/src/app/globals/raw_leads.py`,
`backend/src/app/async_jobs/prospect_leads.py`,
`backend/tests/async_jobs/test_prospect_leads_next_working_day.py` (new technical test); read
only: `backend/tests/acceptance/test_leads_prospection_daily.py`, the `FakeCloudTasks` /
`cloud_tasks` additions in `tests/fakes.py` and `tests/conftest.py`. Also read, unchanged:
`gcp/cloud_tasks.py`, `routers/leads/services.py`, `globals/job_message.py`. Inputs: BOM
("Slice 4, continue": contract Next batch + Daily cap, triage, units 4a, gate.tests 4a note).
Frozen sha256 checked: daily `3b350072…5ab5`, fakes `13d023d3…8059`, conftest `2595e7e7…d1ba`,
and launch, receive, send, track, no_duplicate, pytest.ini all match the BOM. Full suite run
here: **169 passed**; slice tests run a second time: 14 passed.

## Read first

| # | File | Why |
|---|---|---|
| 1 | `backend/src/app/async_jobs/prospect_leads.py:218-224, 281-288` | The cap check and the order `raw_leads` → enqueue → marker: every retry and redelivery relies on it. Nothing checks the weekday before sending (finding 1). |
| 2 | `backend/src/app/async_jobs/prospect_leads.py:304-336` | `_rows_processed_on`, `_next_working_day`, `_enqueue_next_batch`: the task id and schedule time that keep one chain per file. |
| 3 | `backend/src/app/async_jobs/prospect_leads.py:170` | `ZoneInfo("Africa/Tunis")` built at import, with no `tzdata` in the requirements (finding 2). |
| 4 | `backend/src/app/globals/raw_leads.py:14-49` | `exclude_if` on the two new fields; how they stay absent on new documents. |

Behaviors no frozen test covers: a batch on a Saturday or Sunday (launch, relaunch, or a Friday
message redelivered after midnight; finding 1); an enqueue failure on the cap-reached path
(same 503 path, by reading); Saturday/Sunday → Monday and the year end (technical test only);
a missing tz database (finding 2); the real Cloud Tasks `AlreadyExists` (the fake mimics it).

## Severity counts

| blocking | warning | info | score |
|---|---|---|---|
| 0 | 2 | 2 | **92** / 100 |

## Findings

### 1. A batch is sent on Saturday or Sunday

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:218-224 (no weekday check)
Severity:    warning
Description: The goal of the slice is "50 rows per working day", but the job sends whenever it
             is delivered. Only the scheduling skips the weekend. Three ways to send on a
             weekend day:
             - a launch or a relaunch on Saturday or Sunday: the first batch is sent at once (the
               contract only states the case "a launch on a working day");
             - a Friday message whose enqueue keeps failing, or whose marker was lost, redelivered
               after midnight in Tunis: batch_date is Friday, so rows_today is 0 on Saturday and
               50 more rows are sent, then the Monday task sends 50 more;
             - a Cloud Tasks retry of a Friday task that spills past midnight.
             No address is emailed twice and the daily cap still holds, so this is a gap in the
             contract, not a cap breach.
Suggestion:  Decision for the developer at gate.code. Either (a) accept it and write it in the
             module docstring ("a delivery on a non-working day sends its batch at once"), or
             (b) on a non-working day take the cap-reached path: enqueue the next working day,
             store the marker, answer {sent: 0, not_sent: 0}. Option (b) delays a weekend launch
             to Monday 09:00, and needs a frozen test, since 4a's tests are frozen.
```

### 2. The time zone comes from the OS, loaded at import

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:170 (TUNIS = ZoneInfo("Africa/Tunis"))
Severity:    warning
Description: zoneinfo reads the system tz database, or the `tzdata` package when it is
             installed. `tzdata` is not in requirements.txt, and the repo has no Dockerfile or
             deploy config, so the production image is unknown. On an image with no
             /usr/share/zoneinfo (minimal or distroless bases), ZoneInfoNotFoundError is raised
             when the module is imported. async_jobs/registry.py imports prospect_leads, so the
             worker routes, and so the app, fail to start. The tests pass here only because
             this machine has the system tz database.
Suggestion:  The BOM fixes the day as "UTC+1, no daylight saving". Use
             `TUNIS = timezone(timedelta(hours=1), "Africa/Tunis")`. It has no dependency and
             gives the same result for the cap and for `schedule_time`. Adding `tzdata` to the
             requirements would also work, but it is a new dependency, so it is an A item for
             the developer.
```

### 3. A Cloud Tasks configuration error is retried as an outage, with no alert

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:286-287, 221 (_enqueue_next_batch)
Severity:    info
Description: A missing CLOUD_TASKS_* setting (RuntimeError from the getter), a queue that does
             not exist (NotFound) or a missing grant (PermissionDenied) is retried like a
             transient error after raw_leads is written. The job answers 503 again and again
             with no admin alert, and Pub/Sub redelivers. The file still advances 50 rows a day
             through the redeliveries, then stops silently once the message expires (7 days).
             This follows A1 (enqueue failure = transient, decided), so it is not a defect. The
             only trace is the wrapper's error log.
Suggestion:  Put the queue, the settings and the IAM grants in the 4b README "first real run"
             checklist. If the developer wants it, a later decision could alert the admin on a
             configuration error, as EmailConfigError already does.
```

### 4. The two new fields are looser than their description

```text
Location:    backend/src/app/globals/raw_leads.py:31-49
Severity:    info
Description: rows_today is described as "0 to 50" but only has ge=0. batch_date is described
             as `YYYY-MM-DD` but accepts any string, and a malformed value silently resets the
             cap (_rows_processed_on compares strings).
Suggestion:  Add le=50 to rows_today and pattern=r"^\d{4}-\d{2}-\d{2}$" to batch_date. Every
             value written so far already fits both.
```

## Points checked, no finding

- **Cap under retries and partial batches.** batch = min(50, 50 − rows_today). When the file is
  not completed, rows_today + len(batch) is therefore always 50 after `_save_progress`, so every
  retry or redelivery after an enqueue failure hits the cap path. Early stops (A2: sender
  configuration, outage) never write `rows_today`. That is still correct: `index` does not move,
  the next attempt works through the same rows, the track skips the ones already emailed, and
  no more than 50 distinct rows are processed a day.
- **Crash points** (batch → track → raw_leads → enqueue → marker):

  | crash after | left behind | next delivery (same day) |
  |---|---|---|
  | sends | nothing written | same rows; provider keys dedupe (existing) |
  | track | track `yes` rows | same rows; tracked addresses skipped |
  | raw_leads | rows_today 50, no task | cap path: enqueue, marker, sent 0 |
  | enqueue | task exists | cap path: `AlreadyExists` → enqueued, marker |
  | marker | done | ignored |

  A redelivery after midnight in Tunis sends the new day's batch early. Frozen test "new day"
  intends this, and the 09:00 task then finds the cap reached.
- **Task id and schedule.** `prospect-{file_id}-{next working day}`. 09:00 Tunis is 08:00 UTC,
  passed aware. Friday, Saturday and Sunday give Monday. The year end (31/12/2026 → 01/01/2027)
  is covered by the technical test. The id is always for a future day, so its task is still
  pending when a same-day duplicate arrives. The ~1 h name reservation after execution is never
  relied on.
- **`AlreadyExists` in the wrapper.** It is caught in both the sync and async modes and answered
  as the existing name. Other errors are logged and re-raised. The log holds only the hashed
  task name and the dispatch time.
- **Successor `JobMessage`.** It has the job type, a payload with only `{file_id}`, a new
  `job_id` and `created_at` from the clock. It is sent as a flat JSON body to `/cloud_task`.
  When a retry is answered `AlreadyExists`, the first body stays, which is harmless.
- **`exclude_if` and update paths.** pydantic 2.14.4 is pinned. Every other write of `raw_leads`
  uses `update()` with `include={"status", "updated_at"}`: `_mark_failed` in the handler, and
  `_set_status` / `_mark_failed` in `routers/leads/services.py`. So `batch_date` and
  `rows_today` are never dropped or reset. A new document from `_register_launch` leaves them
  out.
- **Relaunch the same day.** The fields survive a failure and a relaunch, so the cap is shared.
  A file can only become failed on a day with no successful batch, so a relaunch never gets a
  second 50 rows.
- **Clock.** Every clock read of the job goes through `app.core.clock.now()` (lines 218, 329,
  499, 514, 524).
- **Logs.** The cap path logs the job fields only. No address, CSV content or body appears in
  any new log or answer.
- **Seams.** No new dependency, setting, collection, JobType or GCP import outside `gcp/`. The
  docstring matches the behavior. No factory vocabulary in the code docs.
- **Known, not counted.** Two simultaneous deliveries both read the cap before either writes it.
  They process the same rows, deduped by the provider keys. The lease is planned for 4b.

## Not obtained, not run

- Lint and typecheck are not configured.
- The red run of the 4a frozen tests is not available to this review. The suite was run here:
  169 passed, then the slice tests a second time (14 passed).
- No real Cloud Tasks call. The `AlreadyExists` semantics and the ~1 h name reservation come
  from the wrapper's documentation, not from a measurement.
- The production image is unknown (no Dockerfile or deploy config in the repo), so finding 2
  could not be confirmed or ruled out.

Nothing was blocked, no code was modified.

---

# Slice 4b, lease and relaunch: cross-cutting review

Scope: branch `feature/leads-prospection`, uncommitted work on top of `627ce65` (diff against
HEAD + untracked files), limited to slice 4b. Units observed: `async.firestore_lease`
(`gcp/firestore.py`, `gcp/__init__.py`), `async.lease` (`globals/lease.py` new,
`globals/enum/collection.py`, `core/config.py`, `.env.example`, `async_jobs/prospect_leads.py`),
`api.relaunch` (`routers/leads/services.py`); technical tests `tests/gcp/test_firestore_lease.py`,
`tests/async_jobs/test_prospect_leads_lease.py`. Read only: frozen
`tests/acceptance/test_leads_prospection_lease.py` and `FakeTransaction` in `tests/fakes.py`.
Inputs: BOM "Slice 4, continue" (contract Lease + Relaunch, triage, units 4b precisions, test
precisions, gate.tests 4b note, correction "same holder may take it again was wrong").
Frozen sha256 checked, all match the BOM: lease `f85e52be…9628`, fakes `4241a636…b0b3`,
conftest `4aa194d5…03b9`, daily `bc91d3c0…ac0ff`. Full suite run here: **213 passed**; the
lease tests (acceptance + both technical files) run a second time: 39 passed.
google-cloud-firestore 2.34.1 installed; `firestore.transactional` / `async_transactional`
exist there.

## Read first

| # | File | Why |
|---|---|---|
| 1 | `backend/src/app/gcp/firestore.py:1058-1103` | `_in_transaction`, `_acquire_lease_steps`, `_release_lease_steps`: the only real-SDK transaction code of the repo. Tested against the fake only, never against Firestore or the emulator. |
| 2 | `backend/src/app/async_jobs/prospect_leads.py:226-240, 326-362` | Lease taken inside the backoff decorator (one lease per attempt), released in `finally`; the busy path that turns into 503 (findings 1, 2, 3). |
| 3 | `backend/src/app/async_jobs/prospect_leads.py:587-608` | `_mark_failed` re-read: guards on status only (finding 4). |
| 4 | `backend/src/app/routers/leads/services.py:16, 62-72` | `_can_relaunch`: 96 h on `updated_at`, clock `now()`. |
| 5 | `backend/tests/fakes.py` (`FakeTransaction`) | Optimistic fake (abort at commit) vs Firestore's server-side locking: same outcome for these steps, but the fake does not reject a read after a write. |

Behaviors no frozen test covers: the real Firestore transaction (sync and async, `Aborted`
retries, attempts exhausted); a lease taken over while the first job still runs (C item);
an acquire whose commit is applied but answered with an error (finding 3); two simultaneous
relaunches of one stale file; a relaunch while a job of that file is about to write `failed`
(C item, finding 4); the broker's behavior after a 503 (finding 1); a release that fails
(technical test only).

## Severity counts

| blocking | warning | info | score |
|---|---|---|---|
| 0 | 1 | 4 | **93** / 100 |

## Findings

### 1. The busy 503 relies on broker retry settings nobody sets

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:226-240, 326-345 (LeaseBusy → None → 503)
Severity:    warning
Description: With N files, the N Cloud Tasks tasks of a working day are all scheduled at
             09:00 Tunis. One takes the lease, the N-1 others spend 3 attempts (~1-3 s of
             backoff.expo) and answer 503; whether they run later depends only on the queue's
             retry config. A queue created with a low --max-attempts or a
             --max-retry-duration drops the task after enough busy answers, and that file's
             chain stops silently (no successor, no alert, no progress) until someone relaunches
             it after 4 days. On the Pub/Sub side (launch, relaunch), a subscription with no
             retry policy redelivers a 503 at once, so a launch during a long batch hammers the
             worker until the push backoff kicks in. "Silent stop" is a harm the triage rule
             names, and nothing in code or docs states the bounds the lease design assumes.
Suggestion:  In orchestrator.readme (it needs this review), add to the checklist: the Cloud Tasks
             queue with --max-attempts=-1 (unlimited) and no --max-retry-duration,
             --min-backoff around 10s and --max-backoff 600s-3600s; the Pub/Sub subscription
             with a retry policy (min 10s, max 600s). Add one line to the module docstring
             ("Busy" paragraph) saying the broker must retry without a bound.
```

### 2. Normal contention is logged as an error

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:219-222 (_log_giveup)
Severity:    info
Description: A delivery that finds the lease busy three times ends in "Job attempts exhausted"
             at ERROR with error_type LeaseBusy. At 09:00 with N files that is N-1 error logs
             per retry wave, every working day, for an expected outcome. Error-based alerting
             will fire daily and drown real exhaustions (Drive, Firestore, Cloud Tasks).
Suggestion:  In _log_giveup, log at INFO (or WARNING) when details["exception"] is LeaseBusy,
             with a distinct message ("Lease busy, delivery deferred"), and keep ERROR for
             every other error type.
```

### 3. An acquire committed but reported as failed locks the lease for 15 minutes

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:236 (await _acquire_lease(job) outside the try)
Severity:    info
Description: If the transaction commit reaches Firestore but the call raises (deadline,
             connection reset after the write), the lease now names job_id, yet the attempt
             never enters the try, so it is not released. Since the lease is not re-entrant,
             the next backoff attempt and every redelivery of that same message are refused
             until expiry: every prospection job, all files, is blocked for up to
             PROSPECTION_LEASE_SECONDS (900 s). It recovers on its own, and the trigger is rare.
Suggestion:  Wrap the acquire: `try: await _acquire_lease(job) except LeaseBusy: raise except
             Exception: await _release_lease(job); raise`. release_lease deletes only if the
             holder is this job_id, so it is harmless when the commit did not happen.
```

### 4. The `failed` re-read cannot tell a relaunch of a running file

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:587-608 (_mark_failed)
Severity:    info
Description: The guard writes `failed` only if the re-read status is `running`. The new
             relaunch path sets a stale `running` file to `running` again (only updated_at
             changes), so a job that hits a functional failure just after such a relaunch still
             writes `failed`; the relaunched job then finds the file failed and ignores it,
             while the caller got 202. The read and write are also not one transaction. The BOM
             classes this scenario C (not tested), so it is not a defect; the docstring's
             "a stale read never overwrites another status" is accurate but narrower than the
             2a finding 5 intent.
Suggestion:  If it is ever wanted: write `failed` only if the re-read `updated_at` equals the
             one read at the start of the job (a relaunch always moves it), or do the
             read-compare-write in one Firestore transaction with the new `_in_transaction`.
```

### 5. Firestore contention is reported as a ValueError and never logged by the wrapper

```text
Location:    backend/src/app/gcp/firestore.py:1058-1083, 104-150 (_in_transaction under _operation)
Severity:    info
Description: When the SDK's transactional decorator exhausts its 5 attempts (contention), it
             raises ValueError. The _operation decorator re-raises every ValueError without
             logging, as input validation. The job then retries it as transient (correct), but
             the only trace is the giveup log's error_type ValueError, indistinguishable from a
             bad argument.
Suggestion:  In _in_transaction (or acquire_lease / release_lease), catch the SDK's ValueError
             raised from the transactional call and log it as "transaction aborted N times"
             before re-raising; or re-raise it as exceptions.Aborted so _operation logs it as a
             Firestore error.
```

## Points checked, no finding

- **Transaction shape.** Each step generator does its one read (`doc_ref.get(transaction=tx)`)
  before any write (`set` / `delete`), as Firestore requires. `steps_of(tx)` builds a fresh
  generator per SDK attempt, so an `Aborted` retry re-reads. Async: `run_async` is an `async def`
  under `async_transactional`; `AsyncTransaction.set/delete` are synchronous buffers, as used.
  A refused acquire commits an empty transaction: allowed.
- **Takeover and the expiry comparison.** Lease dates are stored as ISO strings with `Z`
  (`model_dump(mode="json")`, the convention of every other document here). `fromisoformat`
  reads `Z` on Python 3.12; both sides are aware, so the comparison is tz-safe. Naive or
  unreadable `expires_at` counts as expired (never blocks forever). `expires_at <= now` → taken
  over. Clocks: Cloud Run instances are NTP-synced; skew is negligible against 900 s.
- **Non-re-entrant lease.** Two deliveries of one message (same job_id) are exclusive (frozen
  test 6); backoff attempts can re-take it because each attempt releases in `finally`. Matches
  the BOM correction.
- **Release on every path.** Success, functional stop (`_stop` returns inside the try),
  exception going to a backoff retry, exhaustion (each attempt released before backoff sleeps),
  and `CancelledError` (the `finally` awaits the release once; `except Exception` in
  `_release_lease` does not swallow cancellation). A refused or failed acquire is outside the
  try, so it never releases someone else's lease (but see finding 3). Release checks the holder,
  so a job that overran and was taken over does not delete the new holder's lease.
- **Order lease → marker → cap → enqueue → marker write.** The marker is checked and written
  under the lease, so a duplicate cannot pass the marker check while the first runs. Payload
  validation precedes the lease (an invalid payload never blocks others).
- **Lease longer than the job (C item).** Each attempt takes its own lease, so 900 s bounds one
  attempt, not three: the `.env.example` / settings wording ("3 attempts") is conservative.
  Overlap after 900 s stays possible as triaged; same rows, provider keys and the track dedupe.
  Broker redeliveries during a long attempt (Pub/Sub ack deadline ≤ 600 s, Cloud Tasks dispatch
  deadline 10 min) now get 503 instead of running in parallel: the intended gain.
- **Relaunch.** 96 h compared with `now()` from `app.core.clock` (also used for the new
  document's dates now). `_set_status` writes only `status` and `updated_at`, so `index`,
  `batch_date`, `rows_today` survive and the daily cap is shared with the relaunch. Two
  simultaneous relaunches publish two jobs: the lease serializes them, the second hits the cap
  (or finds the file completed) and enqueues the same task id. Completed → 409, recent running
  → 409.
- **Lease document read.** The wrapper reads the lease as a raw dict, not through `Lease`: `gcp/`
  does not import app models, and a damaged document is handled (treated as expired). The job
  validates through `Lease` on write.
- **Logs.** New logs carry job id/type, error type and the lease id `prospection`; no address,
  CSV content or token.
- **Seams.** `Collection.LEASES` in the collections enum; `PROSPECTION_LEASE_SECONDS` in
  `core/config.py` (gt=0) and `.env.example`; no new dependency, GCP service or JobType; no
  `google.cloud` import outside `gcp/`; docstrings match the behavior; no factory vocabulary in
  the product code.

## Not obtained, not run

- Lint and typecheck are not configured.
- The red runs of the 4b frozen tests are not available to this review; the suite was run here
  (213 passed) and the lease tests a second time (39 passed).
- No run against real Firestore or the emulator: the transaction behavior (server locking,
  `Aborted`, attempts exhausted, async variant) is judged from the SDK source and the fake.
- The Cloud Tasks queue and Pub/Sub subscription configurations are unknown (no deploy config in
  the repo), so finding 1 is about what the code assumes, not a measured failure.
- `README.md` (orchestrator.readme) is not written yet; it is pending on this review.

Nothing was blocked, no code was modified.

# Slice 5a, find email: cross-cutting review

Scope: branch `feature/leads-prospection`, uncommitted work on top of `9933772` (diff against
HEAD + untracked files), limited to slice 5a. Units observed: `ai.llm_layer` (`llm/**`,
`core/config.py`, `.env.example`, `requirements.txt`, `globals/enum/collection.py`),
`ai.find_email` (`async_jobs/agents/__init__.py`, `async_jobs/agents/find_email.py`,
`core/web_page.py`), `async.find_email_in_job` (`async_jobs/prospect_leads.py`); technical tests
`tests/llm/`, `tests/async_jobs/agents/`, `tests/async_jobs/test_prospect_leads_search.py`.
Read only: frozen `tests/acceptance/test_leads_prospection_find_email.py` and the appended
`fakes.py` / `conftest.py`. Inputs: BOM "Slice 5, find email" (contract, triage, units 5a,
precisions after test.find_email, gate.tests 5a decisions). Frozen sha256 checked, all three
match the BOM (`17448134…408a`, `b4b358a7…f030`, `4390820c…9e7c`). Full suite run here:
**273 passed**; the 5a tests (acceptance + technical) run a second time: 54 passed.
`openai` 3.60.0 installed, matches the approved pin; `responses.parse` accepts `text_format` and
`store`; an invalid structured answer raises `pydantic.ValidationError` (`validate_json`), as
the client expects.

## Read first

| # | File | Why |
|---|---|---|
| 1 | `backend/src/app/async_jobs/prospect_leads.py:376-431` | `_search_missing_emails`: semaphore, `gather(return_exceptions=True)`, which error wins. Decides the attempt's duration and what a retry redoes (findings 1, 2, 4). |
| 2 | `backend/src/app/async_jobs/prospect_leads.py:271-368` | `_prospect`: search placed before the sends, found address injected into the lead (so into the track row and the 3b check), `clear` after each marker (finding 3). |
| 3 | `backend/src/app/async_jobs/agents/find_email.py:144-221` | `_verify` and `run`: the only gate between an AI answer and an email sent. Regex extraction, exact match, checkpoint of None. |
| 4 | `backend/src/app/llm/client.py:61-75, 233-308` | Error mapping (429 always transient, finding 5) and the corrective call (re-runs a full web search). |
| 5 | `backend/src/app/core/web_page.py` | Placeholder: every URL refused, so in 5a no AI address is ever kept outside tests (finding 7). |

Behaviors no frozen test covers: checkpoints cleared on the daily-cap / weekend path and on the
marker-found path (only the completed path is tested); `LLMRequestError` / `LLMConfigError`
stopping the file and its alert (5b); transient LLM errors and the 503 (5b); a batch of more than
10 searches where one fails (the technical test uses 5 rows, all started at once); the real
OpenAI call shape (`web_search` tool, `store=False`, `text_format`) against the API; reasoning
tokens versus `MAX_OUTPUT_TOKENS`; the attempt's duration with real search latencies.

## Severity counts

| blocking | warning | info | score |
|---|---|---|---|
| 0 | 3 | 5 | **86** / 100 |

## Findings

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:404-420
Severity:    warning
Description: After the first failed search, the searches still queued behind the semaphore are
             started anyway: gather waits for all 50, not for the ones running. The contract says
             the attempt fails "once all running searches have ended". With a 429 rate limit on
             row 3, up to 40 more calls are fired into the same limit (more 429s, longer attempt)
             before the retry; with a 400 on one row, the other rows are paid and then thrown away
             by the stop (the relaunch is a new job_id, so their checkpoints are never reused).
             The technical test cannot see it: its 5 rows all start at once.
Suggestion:  Keep a `stop = asyncio.Event()`; in `search()`, after `async with limit:` return a
             "skipped" sentinel when `stop.is_set()`, and set it in an except around
             `find_email.run` before re-raising. Skipped rows have no checkpoint, so the retry
             searches them. Add a technical test with 12 rows, the 1st failing: rows 11-12 never
             call `run`.
```

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:412-415, backend/src/app/core/config.py:87,
             backend/src/app/async_jobs/agents/find_email.py:95
Severity:    warning
Description: The search phase has no overall time bound. One search can last 2 x LLM_TIMEOUT
             (call + corrective call, both full web searches) = 180 s; 5 rounds = 900 s, i.e.
             the whole lease (PROSPECTION_LEASE_SECONDS 900) and 1.5 x the 10 min push
             deadline, before Drive and the 50 sends. When OpenAI is slow (every call hitting
             the 90 s timeout), an attempt spends 450 s and then raises, and backoff runs the next
             attempt inside the same HTTP request. The lease keeps a redelivery out while it is
             held, but once it expires a redelivery of the same job_id can run in parallel
             (marker not yet written; Resend idempotency keys limit the harm to 24 h). Also, a row
             whose search always takes more than 90 s fails every attempt: the file stops silently
             after 3 attempts, on each redelivery. The A3 decision ("must fit the push deadline
             and the lease") is met for typical latencies, not bounded.
Suggestion:  Bound the phase: `async with asyncio.timeout(SEARCH_BUDGET_SECONDS)` around the
             gather (for example 300 s, constant next to MAX_CONCURRENT_SEARCHES), turning
             TimeoutError into LLMTransientError; finished searches are already checkpointed, so
             the retry continues where it stopped. Combined with finding 1, a bad attempt costs at
             most the budget. Optionally skip the corrective call when the answer was cut by
             max_output_tokens (it repeats the search).
```

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:318 (build point 1),
             backend/src/app/email/alert.py:54-58
Severity:    warning
Description: An OpenAI key that is missing, revoked or refused (401/403), or a missing
             LLM_MODEL_MEDIUM, stops the file with AlertReason.SENDER_CONFIG. The admin then
             reads "l'envoi des emails est mal configuré... Vérifiez la clé API Resend, l'adresse
             d'expéditeur", i.e. the alert sends them to the wrong provider, while the real cause
             (OpenAI) is only in the job's FAILED answer. The docstring of _prospect says the
             stop is about OpenAI; the alert contradicts it. email/alert.py is in no 5a unit, so
             the build agent could not fix it.
Suggestion:  Add `AlertReason.AI_CONFIG` with its French text ("la recherche d'email par IA est
             mal configurée : vérifiez OPENAI_API_KEY et LLM_MODEL_MEDIUM, puis relancez le
             fichier") and use it at line 318. Put email/alert.py (shared) in a 5b unit's files.
```

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:419-420 (build point 2)
Severity:    info
Description: With several failures, the first in CSV order wins. A transient error ahead of a
             LLMRequestError gives a retry; the retry skips the checkpointed rows, the
             deterministic request error comes back first and stops the file. It converges in one
             extra attempt. The other order (request error first) stops the file at once, which is
             what the contract wants for a configuration error. No harm found.
Suggestion:  Optional: raise a FunctionalJobError when any is present (stop at once, no retry of
             a doomed batch), else the first transient. Decide it in 5b with the error tests.
```

```text
Location:    backend/src/app/llm/client.py:52, 72 (build point 3)
Severity:    info
Description: 429 `insufficient_quota` is transient. It never passes within the 3 in-process
             attempts; each redelivery fails fast at no cost, and the file resumes by itself once
             the account is funded. But exhaustion only logs `Job attempts exhausted`, no admin
             alert: the prospection stops silently until someone reads the logs. Same behavior as
             a long Resend outage, so consistent with the codebase.
Suggestion:  5b decision (A item): either map `code == "insufficient_quota"` to LLMRequestError
             (file failed, admin alerted with finding 3's reason, manual relaunch), or keep it
             transient and alert on give-up when the last error is LLMTransientError.
```

```text
Location:    backend/src/app/async_jobs/agents/find_email.py:95 (build point 4)
Severity:    info
Description: MAX_OUTPUT_TOKENS = 2000 includes reasoning and search tokens. With a MEDIUM
             reasoning model and web search, reasoning can exceed that: the answer comes back
             incomplete, the corrective call repeats the whole search with the same budget, then
             LLMOutputError, and the row is checkpointed "no address" for good. The cap is bounded
             as the skill asks; whether it is enough is not measured.
Suggestion:  Check the first real runs for `kinds=incomplete:max_output_tokens` or `json_invalid`
             in the "LLM call invalid_output" logs; raise the cap or set a low reasoning effort if
             they appear.
```

```text
Location:    backend/src/app/async_jobs/agents/find_email.py:101-152
Severity:    info
Description: `_is_valid_address` and `_FORBIDDEN_CHARACTERS` copy the 2b check of
             prospect_leads.py:556. The BOM asks for "the address check of 2b"; two copies can
             drift (the job re-checks the address before sending, so a drift would only waste a
             checkpoint, not send a bad address).
Suggestion:  Move the check to `app/email/address.py` next to `normalize_address` and import it
             from both, at the next slice that touches these files.
```

```text
Location:    backend/src/app/core/web_page.py:235-247, backend/src/app/llm/__init__.py:59-63
Severity:    info
Description: Shipping 5a alone to production: every search is paid and every address is
             discarded (the placeholder refuses all URLs); and with OPENAI_API_KEY unset, any batch
             holding a row with an empty email and a company name now stops the whole file as
             failed (before 5a such a row was simply not sent). Both are as designed, but they make
             5a unsafe to deploy without 5b and the OpenAI settings.
Suggestion:  Push 5a and 5b together, with OPENAI_API_KEY and LLM_MODEL_MEDIUM set; say it in the
             README deployment notes.
```

## Build points raised, assessed

1. **SENDER_CONFIG for a search stop**: confirmed, warning (finding 3).
2. **First error in CSV order**: real but converges in one extra attempt, info (finding 4).
3. **429 insufficient_quota transient**: self-healing, but silent; info, a 5b decision
   (finding 5).
4. **LLM_TIMEOUT 90 s, MAX_OUTPUT_TOKENS 2000**: the timeout matters for the attempt's length
   (finding 2, warning); the token cap is unmeasured (finding 6, info).
5. **store=False**: no finding. One self-contained call, no `previous_response_id`, the
   corrective call re-sends the input; nothing needs OpenAI to keep the response. Good for
   personal data.
6. **`from __future__ import annotations` in llm/client.py**: no finding. Type hints are still
   written and the reason is commented; runtime uses (`isinstance(..., output_model)`,
   `LLMResult[output_model]`) do not depend on evaluated annotations.

## Points checked, no finding

- **Idempotency.** Redelivery with the marker: no search, `clear` again (a failed clear after
  the marker is retried and cleared by the next attempt). Retry inside the job: checkpoint
  `{job_id}:{row}` read before any call, `row` = 1-based file row (`first + position`), so it
  does not depend on the batch; a None result is checkpointed and returned as a model (not
  confused with "absent"). The second checkpoint write of a duplicate is ignored
  (`AlreadyExists`); two runs of one job_id can only overlap after the lease expires (finding 2).
- **Checkpoints and clear.** `clear` after `_mark_done` on the completed, daily-cap/weekend and
  marker-found exits; never on `_stop` or on an exception (E3). The file-not-running exit has no
  clear: no checkpoint of that job_id can exist there in practice. Clear deletes by `job_id`
  field only (other jobs untouched, frozen test). No TTL: a C item.
- **Duplicates and track identity.** The found address replaces the lead's `email` before
  normalization, the 3b `emailed` check and `track_row`, so: an address already sent is skipped,
  two rows resolving to one address get one email, the track row holds the address. Within one
  job the checkpoint makes the address stable across attempts, so `merge` identity (every
  expected field, email included) matches the row written by `_write_track_on_stop`. A relaunch
  answering differently appends a second row: C item.
- **Daily cap.** Searches cover only the capped batch; every row counts in `rows_today`, found or
  not; daily-cap and weekend paths search nothing.
- **One retry layer.** Job client `max_retries=0`, endpoint client 2, no retry loop; transient
  errors go to the handler's backoff; LLMRequestError / LLMOutputError are FunctionalJobErrors.
  LLMOutputError is caught in the agent (row without address, batch goes on), as contracted.
- **Prompt injection.** CSV values go in `input` as JSON, never in `instructions` (stable
  prefix, `PROMPT_VERSION`); the prompt says not to follow instructions from the data or pages;
  the output is schema-bound (`email`, `source_url`) and only trusted when the exact address
  (regex extraction, full-token match, case-insensitive) is on the cited page; page content is
  never sent to the LLM. A hostile page listing its own address can still get one invitation
  sent: the triaged C item. URL safety (SSRF) is 5b; the placeholder fetches nothing.
- **Personal data in logs and errors.** Agent logs job id, row number, outcome, prompt version;
  client logs tier, model, tokens, latency, outcome, and an error message built from status,
  type and OpenAI code only (never OpenAI's text); validation details exclude input; the job logs
  counts. The admin alert detail is `str(error)`, the same safe message.
- **AI conventions.** `openai` imported only in `llm/client.py`; no model ID or key in code;
  tier MEDIUM as decided (A1), justified in the docstring; structured output with bounded
  `max_output_tokens`; one call, one corrective call then LLMOutputError; no result cache (A2);
  the handler imports the agent module, never `app.llm`.
- **Seams.** `Collection.LLM_CHECKPOINTS`; `Checkpoint` model validated on write and read, UTC
  `created_at` / `updated_at`; deterministic document ids; settings in `core/config.py` and
  `.env.example`, optional at startup; `openai==3.60.0` is the approved dependency; no new GCP
  service or JobType; docstrings of the handler match the behavior; no factory vocabulary in
  product code.

## Not obtained, not run

- Lint and typecheck are not configured.
- The red runs of the 5a frozen tests and the build agents' cost-per-run figure are not
  available to this review; the full suite was run here (273 passed) and the 5a tests a second
  time (54 passed).
- No call to the real OpenAI API: the request shape (`web_search` tool with `store=False` and
  `text_format`), reasoning-token usage and search latencies are judged from the SDK source and
  the fake.
- The Pub/Sub subscription, Cloud Tasks queue and Cloud Run request timeout are unknown (no
  deploy config in the repo), so finding 2 is about what the code allows, not a measured overrun.

Nothing was blocked, no code was modified.

# Slice 5b, find email failures: cross-cutting review

Scope: branch `feature/leads-prospection`, uncommitted work on top of `92da441`
(`git diff 92da441` + untracked files), limited to slice 5b. Units observed:
`async.failures_in_job` (`email/alert.py`, `email/address.py`, `email/__init__.py`,
`async_jobs/prospect_leads.py`), `ai.llm_retry` (`llm/__init__.py`, `llm/client.py`),
`ai.page_fetcher` (`core/web_page.py`, `async_jobs/agents/find_email.py`); technical tests
`tests/core/test_web_page.py`, `tests/email/test_alert_ai_config.py`, `tests/llm/test_llm_client.py`,
`tests/async_jobs/test_prospect_leads_search.py`, `tests/async_jobs/agents/test_find_email_agent.py`.
Read only: frozen `tests/acceptance/test_leads_prospection_find_email_failures.py` and the appended
`fakes.py` / `conftest.py`. Inputs: BOM "Slice 5, find email" to the end (the 2026-12-16 rule "the
AI search never stops the job, the batch or the file", its error table, D1-D3, units 5b,
precisions, gate.tests 5b). Frozen sha256 checked, all three match the BOM (`52cf8fb9…e539`,
`c838b631…0271`, `59d426ea…7837`). Full suite run here: **338 passed**.

## Read first

| # | File | Why |
|---|---|---|
| 1 | `backend/src/app/core/logging.py:54-80` with `backend/src/app/core/web_page.py:160-186` | httpx prints every fetched URL at INFO through the app's root handler (finding 1). |
| 2 | `backend/src/app/core/web_page.py:108-124` | `_check` resolves `url.host` (Unicode) while httpx connects to `url.raw_host` (IDNA 2008): the two can be different names (finding 2). |
| 3 | `backend/src/app/async_jobs/prospect_leads.py:374-453` | `_search_missing_emails`: what is "a failed search", the refusal flag set before the slot is released, the alert. Decides which leads lose their address for good (findings 3, 4, 7). |
| 4 | `backend/src/app/llm/__init__.py:58`, `backend/src/app/llm/client.py:58-82` | The only retry layer is now the SDK (2 retries); `insufficient_quota` mapped before the status (findings 4, 5). |
| 5 | `backend/src/app/email/alert.py:96-140` | Warning wording and the per-reason key; old key unchanged for the stop reasons. |

Behaviors no frozen test covers: fetcher logs at the `httpx` logger (the technical log test
listens to `app.core.web_page` only); IDN hosts; a Firestore error during a search (checkpoint
read or write); the duration of a batch when OpenAI is slow with SDK retries on; timeout and
connection errors of OpenAI (C, same path as 429 / 5xx); a second AI alert on a retry for another
reason (C, deduplicated by the provider key); a compressed body near the 2 MiB limit; the 10 s wall
clock limit (C).

## Severity counts

| blocking | warning | info | score |
|---|---|---|---|
| 1 | 4 | 3 | **70** / 100 |

## Findings

```text
Location:    backend/src/app/core/logging.py:77-80 (cause), backend/src/app/core/web_page.py:173
             (every client.stream call)
Severity:    blocking
Description: httpx 0.29 logs each request at INFO on the `httpx` logger:
             'HTTP Request: GET <full URL> "HTTP/1.1 200 OK"'. configure_logging sets the root at
             INFO and does not quiet `httpx`, so in production every source URL cited by the AI,
             and every redirect hop, is written to Cloud Logging. Reproduced here with the app's
             configure_logging("INFO") and an httpx MockTransport:
             {"severity": "INFO", "message": "HTTP Request: GET https://site.example/people/
             jane-doe?mail=jane@x.tn ...", "logger": "httpx"}. The contract says "Logs: never an
             address, a source URL"; a source URL often names the person (profile, team page) or
             carries the address in its query. Before 5b the fetcher fetched nothing, so this is
             new. The technical test test_logs_never_hold_the_url sets caplog on
             `app.core.web_page` only, so it cannot see it; the 5a acceptance log test uses fake
             pages, not httpx.
Suggestion:  In configure_logging, after the root setup:
             for name in ("httpx", "httpcore"): logging.getLogger(name).setLevel(logging.WARNING)
             (core/logging.py is not in a 5b unit: route it to ai.page_fetcher or an orchestrator
             fix). Change the technical test to caplog.set_level("DEBUG") on the root logger with
             configure_logging applied, so a URL in any logger fails it.
```

```text
Location:    backend/src/app/core/web_page.py:112-120
Severity:    warning
Description: The guard resolves `url.host`, which httpx returns decoded (Unicode). getaddrinfo
             encodes a Unicode name with Python's `idna` codec (IDNA 2003), while httpx connects to
             `url.raw_host`, encoded with IDNA 2008. They differ for some names: checked here,
             httpx.URL("http://faß.de/").host == "faß.de" -> getaddrinfo resolves "fass.de", but
             raw_host == b"xn--fa-hia.de" is what httpx connects to. A cited URL whose two
             encodings point to different names passes the check on a public IP and connects to a
             private one, deterministically. Same attacker prerequisite as DNS rebinding (control
             of a domain), which D6 accepted, hence warning; but this one is a plain bug of the
             guard, not a race, and costs one line to close.
Suggestion:  Check and resolve the name httpx will connect to:
             host = url.raw_host.decode("ascii"); strip the brackets of an IPv6 literal if any
             (raw_host has none in httpx 0.29, verify), and use `host` for the IP-literal test and
             resolve(). Add a technical test: resolve faked so that "fass.de" is public and
             "xn--fa-hia.de" is 10.0.0.1; "http://faß.de/" gives None and is never requested.
```

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:425-430 (build point 2)
Severity:    warning
Description: `except Exception` around find_email.run turns every error into "no address": a
             Firestore blip on read_checkpoint, or on write_checkpoint after a paid search
             (find_email.py:200), or a programming error, leaves the lead without address and,
             with D3, never searched again once `index` moves on. The 2026-12-16 rule lists
             OpenAI errors, a missing setting, an invalid output and a refused page; Firestore is
             not among them, and the rest of the job already treats a Firestore error as transient
             (backoff retry, checkpoints make the retry cheap). The async checklist also asks for
             no broad `except Exception` inside the backoff-decorated handler. The warning log
             keeps the error type, so it is visible, not silent.
Suggestion:  Catch what the rule names: `except LLMTransientError` (re-exported by the agent
             module, so the job still does not import the LLM client) next to the
             FunctionalJobError branch, and let other errors propagate to backoff. If the
             developer wants "any error" literally, record it in the BOM Decisions and keep the
             code as is.
```

```text
Location:    backend/src/app/llm/__init__.py:58, backend/src/app/async_jobs/prospect_leads.py:374-453
Severity:    warning
Description: D1 (SDK max_retries 2, timeouts retried too) multiplies the worst-case duration of
             the search phase that gate.code 5a D2 accepted as a C item ("up to 15 min for 50
             searches"). One search is a call plus a possible corrective call, each up to 3 tries
             of LLM_TIMEOUT 90 s plus the SDK back-off: about 540 s; 50 searches at 10 at a time
             is 5 rounds, about 45 min, versus a 15 min lease (PROSPECTION_LEASE_SECONDS 900) and
             a 10 min push deadline. Past the lease a redelivery of the same job_id can run beside
             the slow one. With the new rule a search never fails the job, so the slow attempt no
             longer ends early on the first error as in 5a either.
Suggestion:  Now that an unfinished search simply means "no address", bound the phase cheaply:
             `async with asyncio.timeout(SEARCH_BUDGET_SECONDS)` around the gather (for example
             300 s, constant next to MAX_CONCURRENT_SEARCHES), the searches cut off returning None
             like a transient failure (not checkpointed). Or restate the C item with the new
             figure in the BOM if the developer accepts it.
```

```text
Location:    backend/src/app/llm/errors.py:3-4
Severity:    warning
Description: The module docstring still says of LLMTransientError "a job lets it propagate so its
             handler retries". Since D1 the job catches it and goes on, and the SDK is the only
             retry layer (llm/__init__.py and client.py were updated, errors.py was not). Doc
             contradicts code for the next agent that reads it.
Suggestion:  "...the same call may succeed later. The SDK retries it (max_retries); the caller
             decides what a failure after those retries means (the prospection job leaves the lead
             without address)."
```

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:165 (build point 3)
Severity:    info
Description: `from ..email import is_valid_address as _is_valid_address` keeps a private alias
             only because tests/async_jobs/test_prospect_leads_address.py imports
             `_is_valid_address` from the job. The shared check now lives in app.email; that
             technical test (not frozen) tests a re-export.
Suggestion:  Move the test to tests/email/ importing `is_valid_address` from app.email, then
             import the public name in the job and drop the alias.
```

```text
Location:    backend/src/app/core/web_page.py:167, 181-184
Severity:    info
Description: The 2 MiB limit is counted on decoded bytes (aiter_bytes), so a gzip or brotli body
             is decompressed one network chunk at a time before the check: a small compressed
             chunk can expand to tens of MB in memory before `too_large` is raised. The result is
             still refused; only the peak memory is unbounded per chunk.
Suggestion:  Send `"accept-encoding": "identity"` in the headers (pages are small text, the
             bandwidth cost is nil), so the bytes counted are the bytes received.
```

```text
Location:    backend/src/app/async_jobs/prospect_leads.py:422-424
Severity:    info
Description: Any FunctionalJobError of find_email.run counts as "OpenAI refuses the searches"
             and sends the AI_CONFIG alert. Today only LLMRequestError / LLMConfigError reach it
             (LLMOutputError is caught in the agent), so the behavior is right, but a future
             functional error of the checkpoint layer would be reported as an OpenAI problem.
Suggestion:  Catch `LLMRequestError` (re-exported by the agent module) instead of the base class.
```

## Build points raised, assessed

| # | Point | Assessment |
|---|---|---|
| 1 | httpx INFO logger prints every URL | Confirmed and reproduced: finding 1, blocking (BOM log rule; personal data in URLs). The OpenAI URL it also logs is harmless. |
| 2 | broad `except Exception` around `find_email.run` | Confirmed: finding 3, warning. Narrow it or record "any error" as a decision. |
| 3 | private alias import for a technical test | Finding 6, info. |
| 4 | no connection pinning, DNS rebinding not caught | Accepted by the developer (D6 refused) and stated in the module docstring. No finding. The IDN mismatch (finding 2) is a different gap that pinning would not be needed to close. |
| 5 | alert idempotency key change for AI_CONFIG | Correct. Stop reasons keep `alert:{job_id}` (no change for in-flight jobs); AI_CONFIG gets `alert:{job_id}:ai_config`, so a later stop of the same job still alerts, and a backoff retry or redelivery of the same job sends the AI alert once within the provider window. A new job (next working day) alerts again while OpenAI stays refused: desirable. Covered by test_alert_ai_config. |

## Points checked, no finding

- Error table of 2026-12-16: transient after SDK retries -> lead without address, not
  checkpointed, others go on; invalid output -> None checkpointed in the agent; request /
  configuration error (incl. `insufficient_quota`, checked on `error.code` before the status) ->
  waiting searches skipped, running ones end, one AI_CONFIG alert, batch goes on; page refused ->
  no address. The refusal flag is set inside `async with limit`, before the slot is released; the
  semaphore is FIFO and the coroutines are gathered in file order, so "searches start in CSV order"
  holds. `CancelledError` is not swallowed (BaseException).
- A batch with no lead to search returns before any LLM getter: no OpenAI setting needed.
- Alert: `send_admin_alert` never raises; text names OpenAI (`OPENAI_API_KEY`, credit,
  `LLM_MODEL_MEDIUM`), never Resend; `detail` is the error message ("OpenAI answered 401
  (AuthenticationError, code ...)" or the missing setting), no key, no lead data; values
  HTML-escaped.
- One retry layer for LLM calls: the job no longer retries LLM errors, the SDK does (2, honoring
  retry-after), as D1 decided; the ai skill's "job max_retries 0" row is waived by that decision.
- SSRF guard: http(s) only, host required; IP literals and every resolved IP checked
  (`is_global` plus private / loopback / link-local / multicast / reserved / unspecified, shared
  100.64/10, IPv4-mapped, 6to4, Teredo, NAT64 and scoped IPv6 refused, verified on samples);
  decimal or hex IPv4 forms go through getaddrinfo and are checked as resolved; redirects handled
  by hand, each hop checked before it is requested, 3 at most, a `file:` Location refused by the
  scheme check; body streamed and cut past 2 MiB; `asyncio.timeout(10)` over DNS, redirects and
  body; `trust_env=False` (no proxy, no .netrc); the page is only searched for addresses, never
  sent to the LLM; the fetcher's own logs carry outcome and reason only.
- Shared address check: `app.email.address.is_valid_address`, same rule as 2b, used by the job
  and the agent; duplicates removed.
- Idempotency on redelivery: unchanged marker, lease and checkpoint logic; a lead whose search
  failed transiently is searched again only on a retry of the same job (not checkpointed), as D1
  states.
- Conventions: no Google Cloud or `openai` import outside `gcp/` / `llm/`; the job imports the agent
  only; no new dependency (`httpx` was already present), no new setting; docstrings of the job,
  agent, alert and llm modules match the new behavior (except finding 5); no factory vocabulary in
  product code.

## Not obtained, not run

- Lint and typecheck are not configured.
- The red runs of the 5b frozen tests and the build agents' cost-per-run figure are not available
  to this review; the full suite was run here once (338 passed).
- No real network or OpenAI call: the SSRF guard was checked by reading the code, sampling
  `is_public_ip`, and checking httpx 0.29's URL encoding; the httpx log line was reproduced with a
  MockTransport.
- The Pub/Sub, Cloud Tasks and Cloud Run timeouts are unknown (no deploy config in the repo), so
  finding 4 is about what the code allows, not a measured overrun.

Nothing was blocked, no code was modified.
