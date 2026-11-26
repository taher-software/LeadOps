---
name: api
description: "LeadOps endpoint conventions (FastAPI router folders, modelsIn/modelsOut/services, ApiResponse, errors, Firestore access, in-code documentation). Preloaded by api-agent; loaded by the orchestrator only for a Lane B change in routers/."
---

# API conventions

## File structure

One folder per resource under `backend/src/app/routers/<resource>/`. Routes live in the
folder's `__init__.py`; never create a separate router file.

| File | Holds |
|---|---|
| `__init__.py` | the `APIRouter` and its routes, nothing else |
| `modelsIn.py` | every request / input Pydantic model of the resource |
| `modelsOut.py` | every response Pydantic model (the content of `ApiResponse.data`) |
| `services.py` | the business logic called by the routes |

`routers/handler/` is the worker intake for async jobs: it belongs to async-agent, not to you.

Imports are relative inside `app` (`from ...globals.response import ApiResponse`), as in the
existing code. Routes are not versioned: no `/api/v1` prefix.

## Routes

- Every route is `async def`, declares `response_model=ApiResponse` and an explicit
  `status_code`, and returns `ApiResponse(data=...)`.
- Route handlers stay thin: validate through `modelsIn`, call one service function, wrap the
  result. No Firestore, Pub/Sub or business rule inside a route.
- A literal sub-path (for example `/<resource>/search`) is declared **before** any
  `/<resource>/{id}` route of the same resource, otherwise the path parameter captures it.
- There is no authentication, no role and no tenant in LeadOps. Do not add `Depends` for
  auth, and never invent one.

```python
router = APIRouter(prefix="/companies", tags=["companies"])


@router.post(
    "",
    response_model=ApiResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create a company",
    description="Stores a target company. The company is created once per domain.",
    operation_id="create_company",
    responses={409: {"description": "A company with this domain already exists"}},
)
async def create_company(body: CompanyCreate) -> ApiResponse:
    """Create a company.

    Business rules:
        - The domain is unique across companies.
    """
    return ApiResponse(data=await services.create_company(body))
```

## Response envelope (real code: `globals/response.py`)

`ApiResponse {status, data, error}`; `None` fields are left out of the JSON.
- Success: `ApiResponse(data=...)`. `data` may be a `modelsOut` model, a list, a dict or a
  scalar.
- `status=Status.FAILED` + `error=Error(type, message, detail)` is **not** used by endpoints:
  it is reserved for the worker routes (async-agent).

## Errors

- Raise exceptions, never convert them to `ApiResponse`. Use
  `HTTPException(status_code=..., detail="...")` with the right code: `404` missing resource,
  `409` conflicting state or duplicate, `422` is produced by Pydantic validation (never raise
  `400` for invalid input).
- `detail` never contains secrets, stack traces or full personal data.
- Every error code a route can raise is listed in its `responses={...}`.

## Firestore access

- Only through `app.gcp`: `get_async_firestore_client()` in async code. Never import
  `google.cloud` outside `gcp/`.
- Methods (all awaited in async mode): `create_document(collection, data, document_id=None)`
  (raises `AlreadyExists`, never overwrites), `get_document`, `get_documents`,
  `find_document`, `find_documents(collection, params)` (equality AND),
  `update_document` (returns `False` when missing, never creates), `delete_document`,
  subcollection variants, `batch_delete`, `delete_matching_documents`.
- Collection names come from one module, never a string literal: the `Collection`
  `StrEnum` in `globals/enum/collection.py` (shared file; the first unit that needs a
  collection creates it and exports it from `globals/enum/__init__.py`).
- Every stored document has a Pydantic model: validate before writing
  (`model.model_dump(mode="json")`) and after reading (`Model.model_validate(doc)`). Include
  `created_at` and `updated_at` in UTC (`datetime.now(UTC)`).

## Atomicity

An endpoint either completes fully or leaves the system unchanged. Use a datastore
transaction when the datastore client supports it; otherwise order the writes so a failure
leaves nothing half-done, and undo what was created (compensating action) on failure. The
current `FirestoreClient` exposes no transaction: if a unit needs one, declare it in the BOM
(change to `gcp/firestore.py`).

## AI calls

A service that needs an AI answer imports `routers/<resource>/agents.py` (owned by ai-agent)
and awaits its `run(...)`. Never import `openai` or the `llm/` client, never write a prompt.
Map the agent's errors to HTTP codes as the BOM states (for example `LLMTransientError` after
the SDK retries → 503).

## Triggering async work

An endpoint never runs a job. It publishes one, and that publish call is written by
async-agent in your `services.py` after your unit is done. Leave a clear seam (a service
function that ends where the job starts) and state it in your hand-off.

## Documentation in code (you own it)

- Route: `summary`, `description`, `tags` (lowercase plural resource), `status_code`,
  `operation_id` (stable, snake_case), `responses` for each error code. Internal routes use
  `include_in_schema=False`.
- Models: `Field(description=..., <constraints>)` on every public field and a realistic
  `model_config = ConfigDict(json_schema_extra={"example": {...}})` (never `"string"`/`0`).
- Docstrings: Google style, business rules and invariants, not parameter types.
- Never use factory vocabulary in docs or docstrings: unit, agent, orchestrator, BOM,
  factory, gate, lane.

## Settings

New configuration goes into `core/config.py` `Settings` (env var, no hard-coded value) and
`backend/.env.example`. Both are shared files: declare them in the BOM.

## Anti-patterns

- Business logic or Firestore calls in `__init__.py`.
- A response model other than `ApiResponse`.
- Collection names or project / topic IDs as string literals.
- Writing a raw dict to Firestore without its Pydantic model.
- Logging request bodies, emails, names or any full personal data.
- Running a handler in-process or importing from `async_jobs/` handler modules.
- Adding a dependency or a GCP service that the BOM does not list as approved.
