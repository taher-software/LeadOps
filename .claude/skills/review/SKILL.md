---
name: review
description: "LeadOps review rubric (severity, scoring, FastAPI / Firestore / async checklists, cross-cutting checks, project anti-patterns). Preloaded by review-agent."
---

# Review rubric

One **cross-cutting** pass per feature, after every build unit is done and the frozen suite is
green. Inputs: the BOM (`.claude/specs/<feature>.md`), the feature branch diff against `main`,
the frozen tests. Output: `.claude/reviews/<feature>.md`.

## Severity

```text
blocking  security issue or data leak · data integrity risk · breaks the BOM contract ·
          crash on a common path · secrets or full personal data in logs or payloads ·
          non-idempotent handler side effect · broken project invariant
warning   missing edge case · unbounded Firestore read · convention drift · doc contradicts
          code · race condition on a non-critical path · missing timeout
info      style, naming, optional refactor
```

Score: start at 100, −15 blocking, −3 warning, −1 info, floor 0. Informational: the
developer reads the severity counts first.

## API layer (`routers/<resource>/`)

- [ ] Routes only in `__init__.py`; inputs in `modelsIn.py`; outputs in `modelsOut.py`; logic in `services.py`
- [ ] Every route: `async def`, `response_model=ApiResponse`, explicit `status_code`, `operation_id`, `summary`, `description`, `tags`, `responses` for every raised code
- [ ] Errors raised as exceptions with the right code (404 / 409; 422 from validation), `detail` leaks nothing internal
- [ ] Literal sub-paths declared before `/{id}` routes
- [ ] Atomic: a failure leaves no half-written state (transaction or compensating action)
- [ ] Every public model field has `Field(description=...)`; realistic examples
- [ ] No auth construct invented (LeadOps has none)
- [ ] List endpoints bounded (limit or pagination stated in the BOM)

## Firestore

- [ ] Access only through `app.gcp` getters; no `google.cloud` import outside `gcp/`
- [ ] Collection names from the single collections module, never literals
- [ ] Every document validated through its Pydantic model on write and on read; UTC `created_at` / `updated_at`
- [ ] No N+1 fan-out reads (use `get_documents` for batches); no unbounded `find_documents` on a growing collection
- [ ] Document ids chosen deliberately (deterministic when used for idempotency)

## Async layer

- [ ] New `JobType` value, new handler file, registry entry; no existing handler edited for new behavior
- [ ] Payload model in `async_jobs/payloads/`; the service imports the payload, never the handler
- [ ] Publish placed after the writes it depends on; payload carries ids, no personal data
- [ ] `backoff` decorator (`max_tries=3`, `on_giveup`, `raise_on_giveup=False`); no hand-rolled retry, no broad `except Exception` inside
- [ ] Functional errors and payload validation errors not retried, answered `FAILED`
- [ ] Idempotent on duplicate `job_id`
- [ ] Worker routes answer 200 on success / functional failure / invalid envelope and 503 only on exhausted retries; `include_in_schema=False`
- [ ] Completion marker recorded on success and checked before any work
- [ ] Right transport (Pub/Sub vs Cloud Tasks) for the BOM's stated need
- [ ] Handler logs job id, type, outcome only

## AI layer (`llm/`, `async_jobs/agents/`, `routers/<r>/agents.py`)

- [ ] `openai` imported only in `llm/`; no model ID or key in code
- [ ] Tier per call matches the BOM; `LARGE` justified
- [ ] Structured output into a Pydantic model; `max_output_tokens` bounded
- [ ] Stable prompt prefix, `PROMPT_VERSION`, no dynamic data in the prefix, minimal input
- [ ] No step that code could do, no two calls where one would do
- [ ] Cache and checkpoints as the BOM decided; `clear` called by the handler after the completion marker
- [ ] No retry loop around a call; job client `max_retries=0`, endpoint client `max_retries=2`
- [ ] Invalid output: one corrective call, then `LLMOutputError`
- [ ] No prompt, input or output in logs
- [ ] Cost per run reported in the hand-off and plausible

## Cross-cutting (the seams)

- [ ] Same entity, same field names and types across `modelsIn`, documents, payloads, `modelsOut`
- [ ] Every BOM acceptance criterion observably achieved; none dropped or reinterpreted
- [ ] No duplicated validation between endpoint models and job payloads
- [ ] A job payload does not expose data the endpoint hides
- [ ] No synchronous chain where the BOM asks for a job
- [ ] In-code docs (OpenAPI, docstrings) match actual behavior and raised codes; no factory vocabulary (unit, agent, orchestrator, BOM, factory, gate, lane)
- [ ] New settings present in `core/config.py` and `.env.example`; new dependencies match the BOM's approved list

## Project anti-patterns (from CLAUDE.md invariants)

- Google Cloud SDK imported outside `app/gcp/`
- Handler with a side effect and no idempotency guard
- Existing handler edited to add behavior instead of a new job
- Endpoint running a handler in-process, or Cloud Scheduler wired to business logic
- Agents (product agents) calling each other directly instead of through jobs / Firestore
- External API (LLM, data provider, email, CRM) called without its integration interface
- A service or handler calling the LLM client or holding a prompt instead of importing the agent module
- Collection, topic, queue or project names hard-coded
- Raw dict written to Firestore without a model
- Secrets or full personal data in logs, error details or payloads
- Missing type hints; Pydantic v1 idioms (`class Config`, `.dict()`)
- Dependency or GCP service not approved in the BOM

## Security focus

Input validated on every user-controlled field · no secret in code, logs or payloads ·
sensitive data not echoed in error messages · external content (scraped pages, provider
data) treated as untrusted · worker routes not exposed in the schema.

## Performance heuristics

Count Firestore round trips per request (flag N+1) · every list bounded · every external call
has a timeout · every retry uses the backoff decorator.

## Finding format

```text
Location:    backend/src/app/routers/companies/services.py:42
Severity:    warning
Description: find_documents() loads the whole companies collection to check one domain.
Suggestion:  use find_document(Collection.COMPANIES, {"domain": domain}).
```

Every finding has location, severity, a concrete description and a real fix.

## Do not flag

Personal style outside this rubric · code outside the feature diff · patterns the codebase
already uses (unless themselves wrong) · speculative future problems · the absence of
lint / typecheck (not configured, stated in the final report).
