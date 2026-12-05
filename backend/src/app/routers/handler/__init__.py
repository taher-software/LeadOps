"""
Worker routes: intake of the async jobs, called by Pub/Sub and Cloud Tasks only.

Access is restricted by the infrastructure (OIDC). The broker reads only the status code: 503 when
the attempts of a job are exhausted (redelivered later), 200 for every other outcome. The body is
read raw, because FastAPI would answer 422 to an unreadable message and have it redelivered.
"""

from fastapi import APIRouter, Request, Response, status

from ...globals.response import ApiResponse
from . import services

router = APIRouter(include_in_schema=False)


@router.post("/pubsub_job", response_model=ApiResponse)
async def pubsub_job(request: Request, response: Response) -> ApiResponse:
    """Run the job of a Pub/Sub push envelope."""
    return await _answer(services.decode_push(await request.body()), response)


@router.post("/cloud_task", response_model=ApiResponse)
async def cloud_task(request: Request, response: Response) -> ApiResponse:
    """Run the job of a Cloud Tasks task, whose body is the `JobMessage`."""
    return await _answer(await request.body(), response)


async def _answer(job_json: bytes, response: Response) -> ApiResponse:
    result, redeliver = await services.run_job(job_json)
    if redeliver:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return result
