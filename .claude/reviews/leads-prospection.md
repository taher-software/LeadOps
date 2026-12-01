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
