"""
LLM access for the whole app, on OpenAI. Only `app.llm.client` imports the `openai` SDK; agents
import from here, and services and job handlers import only the agents.

    from app.llm import ModelTier, get_job_llm_client

    result = await get_job_llm_client().generate(
        tier=ModelTier.SMALL, instructions=INSTRUCTIONS, input=text,
        output_model=Answer, max_output_tokens=200,
    )

Two clients, one retry layer each: the SDK retries transient errors (429 rate limit, 5xx,
timeout, connection), honoring `retry-after`, and nothing else around a call retries them.
    - `get_job_llm_client()`: for agents run by a job. `max_retries=2`. The address search of
      leads prospection is an optional step: a failed search leaves that lead without address and
      the job goes on, so the job never retries LLM errors and the SDK is their only retry layer.
      The job's checkpoints (`read_checkpoint`, `write_checkpoint`, `clear_checkpoints`) still
      make a retry of the job for another reason pay only the steps not done yet.
    - `get_endpoint_llm_client()`: for calls made by an endpoint. `max_retries=2`.

Settings, optional at startup and checked when a client is built or a tier used:
`OPENAI_API_KEY`, `LLM_MODEL_SMALL`, `LLM_MODEL_MEDIUM`, `LLM_MODEL_LARGE`, `LLM_TIMEOUT`.
A missing one raises `LLMConfigError` naming it. The getters are cached: call
`<getter>.cache_clear()` after the settings change, or between tests that each run their own
event loop.

Errors: `LLMTransientError` (retryable), `LLMRequestError` and its `LLMConfigError`,
`LLMOutputError` (both `FunctionalJobError`s: never retried). See `errors`.
"""

from functools import lru_cache

from ..core.config import get_settings
from .checkpoints import Checkpoint, checkpoint_id, clear_checkpoints, read_checkpoint, write_checkpoint
from .client import LLMClient
from .errors import LLMConfigError, LLMOutputError, LLMRequestError, LLMTransientError
from .models import LLMResult, ModelTier

__all__ = [
    "Checkpoint",
    "LLMClient",
    "LLMConfigError",
    "LLMOutputError",
    "LLMRequestError",
    "LLMResult",
    "LLMTransientError",
    "ModelTier",
    "checkpoint_id",
    "clear_checkpoints",
    "get_endpoint_llm_client",
    "get_job_llm_client",
    "read_checkpoint",
    "write_checkpoint",
]

# SDK retries of transient errors, per context (the only retry layer of LLM calls). Jobs retry in
# the SDK too: their handlers do not retry LLM errors (a failed search is skipped, not retried).
JOB_MAX_RETRIES = 2
ENDPOINT_MAX_RETRIES = 2


def _llm_client(max_retries: int) -> LLMClient:
    settings = get_settings()
    api_key = settings.openai_api_key
    if api_key is None or not api_key.get_secret_value():
        raise LLMConfigError("OpenAI is not configured: set OPENAI_API_KEY")
    configured = {
        ModelTier.SMALL: settings.llm_model_small,
        ModelTier.MEDIUM: settings.llm_model_medium,
        ModelTier.LARGE: settings.llm_model_large,
    }
    return LLMClient(
        api_key=api_key,
        models={tier: model for tier, model in configured.items() if model},
        max_retries=max_retries,
        timeout=settings.llm_timeout,
    )


@lru_cache(maxsize=1)
def get_job_llm_client() -> LLMClient:
    """Return the shared LLM client of agents run by a job (2 SDK retries, honoring
    `retry-after`; the job itself does not retry LLM errors).

    Raises:
        LLMConfigError: If `OPENAI_API_KEY` is missing.
    """
    return _llm_client(JOB_MAX_RETRIES)


@lru_cache(maxsize=1)
def get_endpoint_llm_client() -> LLMClient:
    """Return the shared LLM client of calls made by an endpoint (2 SDK retries).

    Raises:
        LLMConfigError: If `OPENAI_API_KEY` is missing.
    """
    return _llm_client(ENDPOINT_MAX_RETRIES)
