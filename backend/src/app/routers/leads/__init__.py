from fastapi import APIRouter, status

from ...globals.response import ApiResponse
from . import services
from .modelsIn import ProspectionStart

router = APIRouter(prefix="/leads", tags=["leads"])


@router.post(
    "/prospection",
    response_model=ApiResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Launch the prospection of a leads file",
    description=(
        "Registers the CSV file and publishes the job that prospects its leads. "
        "The file itself is not opened and no email is sent by this call."
    ),
    operation_id="launch_prospection",
    responses={
        409: {"description": "The prospection of this file is already running or completed"},
        422: {"description": "The file id is missing or malformed; nothing is stored or published"},
        500: {"description": "The job could not be published; the file can be launched again"},
    },
)
async def launch_prospection(body: ProspectionStart) -> ApiResponse:
    """Launch the prospection of one leads file.

    Business rules:
        - A file is launched once; only a failed one can be launched again.
        - A relaunch resumes from the position already reached.
    """
    return ApiResponse(data=await services.launch_prospection(body.file_id))
