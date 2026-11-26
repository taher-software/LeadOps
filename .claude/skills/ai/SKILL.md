---
name: ai
description: "LeadOps AI conventions (product agents and LLM calls on OpenAI behind app/llm, prompt efficiency, model tier per task, result cache, job checkpoints, invalid-output correction, single retry layer). Preloaded by ai-agent; loaded by the orchestrator only for a Lane B change in llm/ or an agents module."
---

# AI conventions

The goal is **cost-efficient agents**: the fewest calls, the smallest model that does the job,
the shortest prompt that keeps quality, and no call paid twice.

## File structure

| Path | Holds | Owner |
|---|---|---|
| `llm/client.py` | `LLMClient`: the only module that imports `openai` | ai |
| `llm/__init__.py` | cached getters `get_job_llm_client()`, `get_endpoint_llm_client()` | ai |
| `llm/models.py` | `ModelTier(StrEnum)`: `SMALL`, `MEDIUM`, `LARGE`; `LLMResult[T]` | ai |
| `llm/errors.py` | `LLMTransientError`, `LLMRequestError`, `LLMOutputError` | ai |
| `llm/cache.py` | result cache helpers (Firestore) | ai |
| `llm/checkpoints.py` | job checkpoint helpers (Firestore) | ai |
| `async_jobs/agents/<agent>.py` | an agent run by a job: input/output models, prompt, steps, `run`, `clear` | ai |
| `routers/<resource>/agents.py` | an agent or LLM call used by an endpoint: input/output models, prompt, `run` | ai |

None of these exist yet: the first ai unit creates `llm/` and declares it in the BOM. Imports
are relative inside `app`, as in the existing code. Nothing outside `llm/` imports `openai`;
services and handlers import only the agent module.

`globals/error.py` (shared) needs `FunctionalJobError`; `LLMRequestError` and `LLMOutputError`
subclass it so a job never retries them. If it does not exist yet, create it in the unit that
needs it (declared in the BOM).

## The client (`llm/client.py`)

Thin wrapper, same shape as `gcp/pub_sub.py`: one class, lazy injectable SDK client, arguments
validated in `__init__`, structured logs without content.

```python
class LLMClient:
    def __init__(self, api_key: SecretStr, models: dict[ModelTier, str],
                 max_retries: int, timeout: float, client: AsyncOpenAI | None = None) -> None: ...

    async def generate[T: BaseModel](
        self, *, tier: ModelTier, instructions: str, input: str,
        output_model: type[T], max_output_tokens: int,
    ) -> LLMResult[T]: ...
```

- The SDK client is `AsyncOpenAI(api_key=..., max_retries=<max_retries>, timeout=<timeout>)`.
- `generate` asks for a **structured output** parsed into `output_model` (the SDK's
  Pydantic parsing, `responses.parse(..., text_format=output_model)`), with
  `max_output_tokens` always set. Check the installed `openai` version for the exact call.
- **Invalid output** (refusal, unparsable, fails `output_model`): one corrective call that
  sends back the validation error, then `LLMOutputError`. Never more.
- Error mapping, so callers never see `openai` exceptions:
  - 429, 5xx, timeout, connection error → `LLMTransientError` (retryable)
  - 400, 401, 403, 404, 422 → `LLMRequestError` (never retried: the same request fails the same way)
- Logs per call: tier, model, input / output / cached tokens, latency, outcome. **Never** the
  prompt, the input or the output.
- `LLMResult[T]` carries `output: T`, `model`, `input_tokens`, `output_tokens`, `cached_tokens`.

### One retry layer (decided)

| Context | Getter | `max_retries` | Who retries transient errors |
|---|---|---|---|
| Job | `get_job_llm_client()` | 0 | the handler's `backoff` decorator (checkpoints make it cheap) |
| Endpoint | `get_endpoint_llm_client()` | 2 | the SDK, honoring `retry-after` |

Never add a `backoff` decorator or a loop around an LLM call: it would multiply the retries.

### Settings

In `core/config.py` (shared) and `backend/.env.example`: `openai_api_key: SecretStr`,
`llm_model_small`, `llm_model_medium`, `llm_model_large`, `llm_timeout`. No model ID or key in
code. Example values in `.env.example`: `gpt-5.6-luna`, `gpt-5.6-terra`, `gpt-5.6-sol`, to be
checked against OpenAI's model and pricing pages when set.

## Choosing the model tier

Pick the **smallest tier that does the task**; the BOM states the tier of every call.

| Tier | Typical tasks |
|---|---|
| `SMALL` | classification, extraction of fields, routing, yes/no checks, short normalization |
| `MEDIUM` | outreach drafting, summaries, needs analysis from several sources |
| `LARGE` | multi-constraint reasoning where `MEDIUM` measurably fails; justified in the BOM |

Split a task across tiers when it helps: `SMALL` filters or extracts, `MEDIUM` writes only for
what passed.

## Prompt efficiency

- **Stable first, variable last**: instructions, rules, schema and examples form a fixed
  prefix (cached automatically by OpenAI on long prefixes); the per-call data goes at the end.
  Never put a timestamp, an id or user data in the prefix.
- The instructions are a module-level constant with a `PROMPT_VERSION` string; change the
  version whenever the prompt changes.
- Structured output instead of "answer in JSON" instructions; the output model is the schema.
  Keep output fields to what the caller uses.
- Send only the fields the task needs; clean HTML to text; truncate long sources to a stated
  budget.
- Few-shot only when zero-shot fails, and as few examples as possible.
- `max_output_tokens` sized to the output model, never left open.
- Code before model: deduplication, regex extraction, filtering and arithmetic are Python.

## Fewer calls

- **Merge steps**: one call returning a structured object beats several calls on the same
  input.
- **Result cache**, systematic when the BOM approves it (A item, per feature):
  - collection `Collection.LLM_CACHE`, document id = sha256 of
    (`PROMPT_VERSION`, model, normalized input);
  - read before calling, write after a valid output;
  - a prompt or model change changes the key: no explicit invalidation.
- **Batch API** (about half price, results within 24 h) for scheduled, non-urgent bulk work,
  when the BOM decides it; never on an endpoint.

## Agents run by a job (`async_jobs/agents/<agent>.py`)

```python
async def run(job_id: str, data: QualifyInput) -> QualifyOutput: ...
async def clear(job_id: str) -> None: ...
```

- Each step stores its validated result as a **checkpoint**: collection
  `Collection.LLM_CHECKPOINTS`, document id `{job_id}:{step}`, with `job_id` as a field.
  Before a step, read its checkpoint and skip the call if present.
- Checkpoints survive a failed attempt and an exhausted job (the worker route answers 503 and
  the broker redelivers), so a retry pays only the steps not done yet.
- `clear(job_id)` deletes the job's checkpoints. The **handler** calls it after it has stored
  the result and the completion marker (async skill). `run` never deletes its own checkpoints.
- Errors: let `LLMTransientError` propagate (the handler's `backoff` retries);
  `LLMRequestError` / `LLMOutputError` are `FunctionalJobError`s (answered `FAILED`, no retry).

## Agents or calls used by an endpoint (`routers/<resource>/agents.py`)

- Endpoint or job is the **developer's decision per feature** (A item): an interactive answer
  (for example a chatbot) cannot wait for a queue; a long, multi-step, retry-heavy agent
  usually should. The BOM records the trade-off.
- `run(data) -> Output`, no `job_id`, so **no checkpoints**: a failed request is a failed
  request. The result cache applies.
- Errors propagate as exceptions; the api unit maps them in `services.py` (the BOM states the
  HTTP code).
- Streaming responses are not covered yet: they would need an A decision (not an
  `ApiResponse`).

## Firestore

Through `app.gcp` getters only; every cache and checkpoint document has a Pydantic model with
UTC `created_at` / `updated_at`; collection names from `globals/enum/collection.py`.

## Documentation in code

Each agent module opens with a Google-style docstring: purpose, caller (handler or service),
tier per step, cache policy, checkpoint steps, failure modes. Input/output models carry
`Field(description=...)`. No factory vocabulary (unit, agent station, orchestrator, BOM,
factory, gate, lane).

## Verification

Unit tests never call OpenAI: the `llm_fake` fixture (test skill) replaces the SDK client and
returns recorded responses. No paid evaluation script. Prompt quality is reviewed by the
developer on the recorded examples.

## Anti-patterns

- Importing `openai` outside `llm/`, or hard-coding a model ID or the key.
- A retry loop or `backoff` around an LLM call.
- Two calls where one structured call would do; an LLM call for what code can do.
- Dynamic data in the prompt prefix; open `max_output_tokens`.
- `LARGE` without a justification in the BOM.
- Logging prompts, inputs or outputs.
- Deleting checkpoints inside `run`, or before the completion marker is stored.
- Parsing free text with regex instead of using a structured output.
