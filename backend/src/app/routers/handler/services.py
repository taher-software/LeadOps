import base64
import logging

from ...async_jobs.registry import HANDLERS
from ...globals.enum import Status
from ...globals.error import Error
from ...globals.job_message import JobMessage
from ...globals.response import ApiResponse
from .modelsIn import PubSubEnvelope

logger = logging.getLogger(__name__)


def decode_push(body: bytes) -> bytes:
    """Return the JSON carried by a Pub/Sub push, or nothing if the envelope is unreadable."""
    try:
        envelope = PubSubEnvelope.model_validate_json(body)
        return base64.b64decode(envelope.message.data, validate=True)
    except ValueError:  # Invalid JSON, envelope or base64.
        return b""


async def run_job(body: bytes) -> tuple[ApiResponse, bool]:
    """Run the handler of a JSON `JobMessage`.

    Returns:
        The response, and whether the message must be redelivered (attempts exhausted).
    """
    try:
        job = JobMessage.model_validate_json(body)
    except ValueError:
        job = None
    handler = HANDLERS.get(job.job_type) if job else None
    if job is None or handler is None:
        logger.error("Job message refused: unreadable or unknown job type")
        return _failed("InvalidJobMessage", "The message is unreadable or its job type unknown"), False

    response = await handler(job)
    if response is None:
        return _failed("RetryExhausted", "The job failed, it will be delivered again later"), True
    return response, False


def _failed(error_type: str, message: str) -> ApiResponse:
    return ApiResponse(status=Status.FAILED, error=Error(type=error_type, message=message))
