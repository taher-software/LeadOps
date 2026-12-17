---
name: test
description: "LeadOps testing conventions (pytest layout, fixtures to build, Firestore/Pub/Sub/Cloud Tasks fakes, scenario coverage, test-first delivery). Preloaded by test-agent; loaded by the orchestrator only for a Lane B change in backend/tests/."
---

# Test conventions

**Stack**: FastAPI · Pydantic v2 · Firestore · Pub/Sub · Cloud Tasks. No ORM, no SQL, no
auth, no roles, no tenants.

## Goal

The suite shows, before any code, that the need was understood. The developer reads all of it in
about 20 minutes per slice. It does not try to prove that nothing can ever break.

- One test = one behavior the developer cares about, with a one-line description in business
  terms as its docstring.
- Enter through the endpoint or the worker route; fake only the external services.
- One representative value per behavior. No variations of the same case, no microsecond
  boundaries, no failure injected at every step, no test of a fake.
- Cases of the triage's C list are not tested.
- Arrange details live in fixtures and factories, so a test shows only what it is about.

## Run

```bash
cd backend && .venv/bin/python -m pytest -q          # whole suite
cd backend && .venv/bin/python -m pytest tests/routers/test_companies.py -q
```

Pytest config (created by the first test unit, in `backend/pytest.ini`): `pythonpath = src`,
`testpaths = tests`, `asyncio_mode = auto`. Imports are absolute from `app`
(`from app.globals.response import ApiResponse`).

## Layout

| Tests for | Location |
|---|---|
| **A slice (frozen, reviewed by the developer)** | `tests/acceptance/test_<feature>_<slice>.py` |
| Technical tests (optional, written by the build agent) | the mirror of `src/app/`, below |
| Endpoints | `tests/routers/test_<resource>.py` |
| Worker routes | `tests/routers/test_handler.py` |
| Async handlers | `tests/async_jobs/test_<job>.py` |
| AI agents | `tests/async_jobs/agents/test_<agent>.py`, `tests/routers/<resource>/test_agents.py` |
| LLM client | `tests/llm/test_client.py` |
| Endpoint → publish → handler paths | `tests/integration/test_<feature>.py` |
| GCP wrappers / helpers | `tests/gcp/`, `tests/globals/`, `tests/core/` (only when a unit says so) |
| Factories | `tests/factories/<resource>.py` |
| Firestore double | `tests/fake_firestore.py` |
| Shared fixtures | `tests/conftest.py` (+ local `conftest.py` per directory) |

## Fixtures to build in `tests/conftest.py`

| Fixture | Gives |
|---|---|
| `settings_env` (autouse) | sets the required env vars (`GOOGLE_CLOUD_PROJECT`, `PUBSUB_JOBS_TOPIC`, …) with `monkeypatch.setenv` and clears `get_settings` and every `app.gcp` getter cache before and after each test |
| `fake_db` | a fresh in-memory `FakeFirestore` per test, installed by monkeypatching `firestore.Client` / `firestore.AsyncClient` as seen from `app.gcp.firestore`, so every module using the getters gets it with no per-module patch |
| `publish_spy` | replaces `pubsub_v1.PublisherClient` as seen from `app.gcp.pub_sub` with a fake that records `(topic, data, attributes)` and returns a resolved future |
| `task_spy` | same idea for the Cloud Tasks SDK client used by `app.gcp.cloud_tasks` (once it exists) |
| `llm_fake` | replaces `AsyncOpenAI` as seen from `app.llm.client` with a fake that returns **recorded responses** (fixtures in `tests/llm/recordings/`) or raises a chosen error (429, 5xx, timeout, 400), and records each call (model, max output tokens) |
| `client` | an `httpx.AsyncClient` on `ASGITransport(app=<the FastAPI app>)` |
| `no_real_network` (autouse) | any construction of a real GCP or HTTP client not replaced by a fake fails the test |

`FakeFirestore` implements exactly what `gcp/firestore.py` calls: `collection`, `document`,
`get`, `create` (raises `AlreadyExists`), `set`, `update` (raises `NotFound`), `delete`,
`add`, `where(filter=FieldFilter)`, `select`, `limit`, `stream`, `get_all`, `batch`, sync and
async variants. Extend it only with what a new wrapper method calls.

The FastAPI app is `app` in `backend/src/app/main.py`, owned by the orchestrator (it does not
exist yet). Until it exists, the `client` fixture is an anomaly, not a guess.

**Patch the calling module, not the definition site.** Each module binds its own
`from ... import` names. Firestore, Pub/Sub and Cloud Tasks are the exception: they are faked
at the SDK constructor, so new modules are covered automatically.

## Factories (factory-boy)

- Build **plain dicts** (`class Meta: model = dict`); relations are id strings passed
  explicitly. No `SubFactory`.
- Split payload and document when they differ: `CompanyCreatePayloadFactory` (request body)
  vs `CompanyDocFactory` (stored shape, with `id`, `created_at`, `updated_at`).
- Usable with zero overrides; a test overrides only what it is about. `Faker` for human-like
  fields, enum `.value` for enum fields.

## Naming

```text
File:      test_<module_under_test>.py   (docstring: source files covered, behaviors, exclusions)
Class:     class Test<ThingUnderTest>:   """POST /companies"""
Function:  def test_<behavior>_<expected_outcome>
```

Names end in the observable outcome: `_returns_201`, `_is_idempotent`, `_does_not_retry`.

## Status codes in this codebase

| Situation | Code | Body |
|---|---|---|
| Created | `201` | `{"status": "success", "data": ...}` |
| Read / update / delete | `200` | same |
| Resource not found | `404` | `{"detail": "..."}` (raised `HTTPException`) |
| Duplicate / conflicting state | `409` | `{"detail": "..."}` |
| Pydantic validation, bad enum | `422` | FastAPI default `{"detail": [...]}` |
| `/pubsub_job`, `/cloud_task`: success, functional failure, invalid envelope | `200` | `ApiResponse`, `status: failed` + `error` on failure |
| `/pubsub_job`, `/cloud_task`: retries exhausted | `503` | `ApiResponse`, `status: failed`, `error.type: RetryExhausted` |

## Reminder of useful scenarios

A memory aid, **not a checklist**: pick those the slice's contract makes meaningful. Only the
duplicate delivery of a handler is mandatory.

**Per endpoint**
```text
[ ] happy path, one per meaningful success shape (assert status AND body AND stored document)
[ ] 422 per missing required field and per invalid field / enum
[ ] 404 whenever the path carries an id
[ ] one test per business rule in the contract (409 ...)
[ ] publishes <job_type> with the expected payload (publish_spy / task_spy)
[ ] leaves documents unchanged when the request is rejected
[ ] filters, one per supported filter (lists only)
```

**Per async handler** (call the handler directly with a `JobMessage`, never through Pub/Sub)
```text
[ ] success: assert the side effect by reading the document back
[ ] duplicate delivery (same job_id twice): no second side effect      ← mandatory (CLAUDE.md)
[ ] redelivery after success: completion marker short-circuits, nothing redone
[ ] transient failure is retried: assert the call count (max 3)
[ ] functional failure is not retried, returns status failed
[ ] malformed payload returns status failed, not retried
[ ] missing target document
```
Neutralize the backoff wait (monkeypatch `asyncio.sleep` in the handler module, or patch
`backoff`'s wait generator) and assert call counts, never elapsed time.

**Per worker route**
```text
[ ] valid message reaches the registered handler and returns its ApiResponse with 200
[ ] invalid base64 / JSON / unknown job_type returns 200 with status failed
[ ] functional failure returns 200 with status failed
[ ] retries exhausted returns 503 with status failed (so the broker redelivers)
```

**Per AI agent** (with `llm_fake`, never a real call)
```text
[ ] valid recorded response is parsed into the output model
[ ] uses the tier stated in the BOM (assert the model sent) and a bounded max output tokens
[ ] cache hit: second run with the same input makes no call                (when cached)
[ ] resumes from checkpoints: steps already stored make no call            (job agents)
[ ] clear(job_id) deletes only that job's checkpoints                      (job agents)
[ ] invalid output: one corrective call, then LLMOutputError
[ ] 429 / 5xx / timeout raise LLMTransientError; 400 / 401 raise LLMRequestError
```

**Per integration path**: endpoint → publish (spy) → handler fed with the spied message →
side effect, plus one failure propagation case.

## Time

`freezegun` is not a dependency. Pin time by monkeypatching the `datetime` name in the module
under test with a subclass whose `now()` returns a fixed UTC value. Every assertion on
`created_at` / `updated_at` or a schedule time pins it.

## Independence and assertions

- Any order, no shared mutable state, no real network or GCP, no wall clock, no writes
  outside `tmp_path`. Run twice, same result.
- One test = one behavior; arrange / act / assert separated by a blank line.
- Assert concrete values (`== 201`, document content, spy content), never `!= 500`, never a
  deep `call_args` chain.

## Test-first delivery

1. Derive scenarios from the BOM contract only. **Never read the implementation of the unit
   under test.** If the contract is silent or ambiguous on a scenario, raise an anomaly.
2. Write the slice's suite with its fixtures and factories, runnable as is.
3. Every test fails on **its own assertion or on the missing endpoint / handler / module**,
   never on a broken fixture, import typo or missing dependency.
4. Hand back the one-line descriptions, the estimated review time, the run output, one line
   per test naming why it fails.
5. Once validated, the files are **frozen**: nobody edits them to make code pass. A wrong
   frozen test is an anomaly for the developer.

## When a test reveals an upstream bug (after freeze, on a later unit)

Write the test with the expected behavior, mark it
`@pytest.mark.xfail(reason="Upstream bug: ...")`, raise a `warning` anomaly naming the
owning unit. Never modify production code.

## Anti-patterns

- Many variations of one behavior: the suite becomes unreadable and the gate useless.
- Tests that still pass when the production code is broken.
- `MagicMock` in place of `fake_db`.
- Making an endpoint run its handler in-process instead of asserting the publish.
- Auth, role or tenant scenarios: LeadOps has none.
- A real OpenAI call, or a paid evaluation run, in the suite.
- Django/ORM idioms.
- One test covering create → list → update → delete.
