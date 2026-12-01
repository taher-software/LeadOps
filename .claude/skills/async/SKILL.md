---
name: async
description: "LeadOps async job conventions (JobType, JobMessage, Pub/Sub and Cloud Tasks publishing, the two worker routes, handlers with backoff, idempotency, in-code job documentation). Preloaded by async-agent; loaded by the orchestrator only for a Lane B change in async_jobs/ or routers/handler/."
---

# Async job conventions

## Flow

```text
service publishes a JobMessage ──▶ Pub/Sub push ──▶ POST /pubsub_job ──┐
                                └▶ Cloud Tasks  ──▶ POST /cloud_task ──┴▶ registry[job_type] ──▶ handler
```

The endpoint and the handler are coupled **only** through the message. A service never
imports a handler or the registry, and never runs a job in-process. Cloud Scheduler publishes
to Pub/Sub (or calls an endpoint that publishes); it never calls a handler.

## File structure

| Path | Holds |
|---|---|
| `globals/enum/job_type.py` | `JobType(StrEnum)`: one snake_case value per job. Never rename or remove a value that may still be in flight |
| `globals/job_message.py` | `JobMessage {job_id, job_type, created_at, payload}` (exists), imported by services, handlers and worker routes |
| `routers/handler/modelsIn.py` | the Pub/Sub push envelope model |
| `routers/handler/__init__.py` | the two worker routes |
| `async_jobs/__init__.py` | the registry: a plain `dict[JobType, Handler]` |
| `async_jobs/<job>.py` | one handler per job, in its own file |
| `async_jobs/agents/<agent>.py` | AI agents run by handlers: **owned by ai-agent**, you only import and call them |
| `async_jobs/payloads/<job>.py` | the job's Pydantic payload model, importable by the publishing service without importing the handler |
| `gcp/cloud_tasks.py` | Cloud Tasks wrapper (**does not exist yet**; see below) |

The first unit that needs a missing file creates it and declares it in the BOM.

## Choosing the transport

- **Pub/Sub**: fire-and-forget events and fan-out, no scheduling.
- **Cloud Tasks**: a job that needs a delay or a schedule time, rate limiting, or per-task
  retry control.
The BOM states the transport of every job.

## Publishing (you write the call in the triggering `services.py`)

```python
job = JobMessage(
    job_type=JobType.ENRICH_COMPANY,
    payload=EnrichCompanyPayload(company_id=company_id).model_dump(mode="json"),
)
await get_async_pubsub_client().publish(job, **job.attributes)   # Pub/Sub
```

- `get_async_pubsub_client()` (async code) or `get_pubsub_client()` (sync code), from
  `app.gcp`. `publish` raises on `NotFound`, `PermissionDenied`, timeout: let it propagate
  unless the BOM defines another behavior.
- Publish **after** the writes it depends on succeeded.
- The payload carries ids, never full personal data.

### Cloud Tasks wrapper (to build, the first time a job needs it)

Copy the shape of `gcp/pub_sub.py`: one class, `is_async` flag, lazy injectable SDK client,
arguments validated in `__init__`, errors logged without message bodies and re-raised, a
cached getter in `gcp/__init__.py`. It enqueues an HTTP task whose body is the JSON
`JobMessage` and whose target is `POST /cloud_task`, with an OIDC token for the push service
account. Requires the approved `google-cloud-tasks` dependency. Queue, location, target URL
and service account come from `Settings` and `.env.example`. They are **configured by the
orchestrator** in a dedicated change; until they exist in `core/config.py`, a unit that needs
Cloud Tasks stops with an anomaly instead of naming them.

## Worker routes (`routers/handler/__init__.py`)

- `POST /pubsub_job`: Pub/Sub push only. Body is the push envelope
  `{message: {data: <base64 JSON>, messageId, publishTime, attributes}, subscription}`.
  Decode `message.data`, validate it as `JobMessage`.
- `POST /cloud_task`: Cloud Tasks only. Body is the flat `JobMessage` JSON.
- Both look the handler up in the registry by `job_type` and **return its `ApiResponse`**.
- Status code by outcome — the broker reads only the status:

  | Outcome | HTTP | Body | Broker |
  |---|---|---|---|
  | Success | 200 | `ApiResponse(data=...)` | acks |
  | Functional failure (`FunctionalJobError`, invalid payload) | 200 | `status=FAILED`, `error` | acks, never redelivers |
  | Invalid envelope (bad base64 / JSON, unknown `job_type`) | 200 | `status=FAILED`, `error.type="InvalidJobMessage"` | acks |
  | **Retries exhausted** (`backoff` gave up on a transient error) | **503** | `status=FAILED`, `error.type="RetryExhausted"` | redelivers later per its own retry policy |

  Only the exhausted case returns a non-2xx, so the broker retries it later; everything that
  cannot succeed on a retry is acked. Broker-side retries must be **bounded**: a dead-letter
  topic with a max delivery attempts on the Pub/Sub subscription, `max_attempts` on the Cloud
  Tasks queue. That is infrastructure configured outside the code; a unit whose job relies on
  it states it in its hand-off.
- `include_in_schema=False`, no app authentication: access is restricted at the infrastructure
  level (push / task OIDC).
- Never send a Pub/Sub push to `/cloud_task` or a Cloud Tasks body to `/pubsub_job`.

## Handlers

1. `async def <job>(job: JobMessage) -> ApiResponse`. Parse the payload first:
   `payload = EnrichCompanyPayload.model_validate(job.payload)`.
2. **Retry is the `backoff` decorator** (approved dependency) — never a hand-rolled loop,
   `time.sleep`, or a `giveup` predicate:
   ```python
   @backoff.on_exception(
       backoff.expo, Exception, max_tries=3,
       on_giveup=_log_giveup, raise_on_giveup=False,
   )
   async def enrich_company(job: JobMessage) -> ApiResponse:
       try:
           payload = EnrichCompanyPayload.model_validate(job.payload)
           ...
           return ApiResponse(data={"company_id": payload.company_id})
       except (FunctionalJobError, ValidationError) as e:
           logger.warning("Job %s skipped: %s", job.job_id, type(e).__name__)
           return ApiResponse(status=Status.FAILED, error=Error(type=type(e).__name__, message=str(e)))
   ```
   - `FunctionalJobError` (invalid input, business rule) and payload `ValidationError`:
     logged, answered `FAILED`, **no retry**. `FunctionalJobError` lives in
     `globals/error.py` (shared file); it does not exist yet, the first handler creates it.
   - Any other error (system, external API, transient) propagates: the decorator retries up to
     `max_tries=3`. On exhaustion `on_giveup` logs and the call returns `None`; the worker
     route turns `None` into `ApiResponse(status=FAILED, error=Error(type="RetryExhausted", ...))`
     with **HTTP 503**, so the broker redelivers the message later.
3. **Idempotent**: delivery is at least once, and an exhausted job is redelivered by the
   broker on purpose. Record a **completion marker** when the job succeeds (a
   `job_runs/{job_id}` document with `status: done`, or the final document stored under the
   `job_id`) and check it first: a redelivery of a finished job returns success without
   redoing anything. Replaying the same `job_id` causes no duplicate
   side effect. Use a deterministic document id (the `job_id` or a business key) with
   `create_document(..., document_id=...)` and treat `AlreadyExists` as "already done", or
   check the document state before any side effect.
4. **Handlers that run an AI agent** call `await <agent>.run(job.job_id, data)`, store the
   result, record the completion marker, **then** `await <agent>.clear(job.job_id)` to delete
   the agent's checkpoints. Let `LLMTransientError` propagate (backoff retries it);
   `LLMRequestError` and `LLMOutputError` are `FunctionalJobError`s. Never call the LLM client
   or write a prompt in a handler.
5. Register `JobType.X: handler` in `async_jobs/__init__.py`. To add behavior, add a new job;
   never edit an existing handler for it.
6. Logs: job id, job type, outcome. Never the payload values or personal data.

## Firestore

Same rules as the api skill: only `app.gcp` getters (`get_async_firestore_client()`), a
Pydantic model per document, UTC `created_at` / `updated_at`, collection names from
the `Collection` `StrEnum` in `globals/enum/collection.py`.

## Documentation in code (you own it)

- Each handler module opens with a Google-style docstring: trigger (which service publishes
  it, which transport), payload model, behavior, idempotency key, failure modes (functional /
  retried / exhausted).
- Payload models: `Field(description=...)` on every field and a realistic example.
- No factory vocabulary: unit, agent, orchestrator, BOM, factory, gate, lane.

## Anti-patterns

- Importing a handler or the registry from a service or a route.
- A worker route returning a non-2xx status for anything other than exhausted retries (it would make the broker redeliver what cannot succeed).
- Hand-rolled retry, `time.sleep`, or catching `Exception` inside the handler (it defeats
  `backoff`).
- A side effect (write, email, external call) without an idempotency guard.
- Editing an existing handler to add a new behavior.
- Publishing before the data the job reads is written.
- Topic, queue or project names as string literals.
