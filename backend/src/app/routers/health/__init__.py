from fastapi import APIRouter, status

from src.app.globals.response import ApiResponse
from .modelsOut import Health

router = APIRouter(tags=["health"])


@router.get(
    "/health",
    response_model=ApiResponse,
    status_code=status.HTTP_200_OK,
    summary="Health check",
    description=(
        "Answers as long as the API process is running. It does not call Firestore or "
        "Pub/Sub, so a Google Cloud outage never makes the container look unhealthy."
    ),
    operation_id="health",
)
async def health() -> ApiResponse:
    """Report that the API process is alive.

    Business rules:
        - No external call: the answer depends only on the process being up.
    """
    return ApiResponse(data=Health())
