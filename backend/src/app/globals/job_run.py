from enum import StrEnum

from pydantic import AwareDatetime, BaseModel, Field

from .enum import JobType


class JobRunStatus(StrEnum):
    """Outcome of one job."""

    DONE = "done"


class JobRun(BaseModel):
    """Completion marker of one job, stored in `job_runs/{job_id}`."""

    job_type: JobType = Field(description="Type of the job.")
    status: JobRunStatus = Field(description="Outcome of the job.")
    created_at: AwareDatetime = Field(description="Creation of the marker (UTC).")
    updated_at: AwareDatetime = Field(description="Last change of the document (UTC).")
