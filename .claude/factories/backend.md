# Backend playbook

**Path**: `backend/` · **Stack**: FastAPI, Pydantic v2, Firestore, Pub/Sub, Cloud Tasks, OpenAI ·
**test_first**: true · **Checks**: `cd backend && .venv/bin/python -m pytest -q` (lint and
typecheck: none).

## Stations

| Station | Agent | Takes |
|---|---|---|
| Tests | `test-agent` | One test unit per slice: a short frozen acceptance suite derived from the BOM |
| API | `api-agent` | One endpoint, or one cohesive endpoint group of a resource |
| Async | `async-agent` | One job: type, payload, handler, registration, publish call; or one worker-route / transport change |
| AI | `ai-agent` | One product agent or LLM call (prompt, models, tier, cache, checkpoints), or one change to the `llm/` OpenAI client |
| Review | `review-agent` | One cross-cutting pass per slice, before the developer's code review |

## Typical split

- One `api.<resource>_<action>` unit per endpoint (or CRUD group when the endpoints share one
  `services.py` and would serialize anyway).
- One `async.<job>` unit per JobType. It `needs` the api unit of the service it publishes from.
- Shared files (`core/**`, `globals/**`, `gcp/**`, `requirements.txt`, `.env.example`) are
  listed per unit in the BOM so the orchestrator can serialize the units that touch them.
- `backend/src/app/main.py` (the FastAPI app, `include_router` lines) belongs to the
  orchestrator: no agent edits it, so new routers never serialize on it.
- Cloud Tasks settings are configured by the orchestrator in a dedicated change.
- Other missing infrastructure (test infrastructure, `gcp/cloud_tasks.py`, worker routes,
  `globals/enum/collection.py`) is built by the first unit that needs it, declared in that BOM.

## Current state of the code (Nov 2026)

- Exists: `gcp/firestore.py`, `gcp/pub_sub.py`, cached getters in `gcp/__init__.py`,
  `core/config.py`, `globals/response.py` (`ApiResponse`), `globals/error.py` (`Error`),
  `globals/enum/` (`JobType` empty, `Status`), `routers/handler/modelsIn.py` (`JobMessage`).
- Missing: FastAPI app, any router, any handler, worker routes, Cloud Tasks wrapper, `llm/` client,
  collections module, tests and their dependencies (pytest is not installed yet).
