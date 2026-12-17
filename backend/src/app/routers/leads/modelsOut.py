from pydantic import BaseModel, ConfigDict, Field


class ProspectionLaunched(BaseModel):
    """Prospection handed over to the worker."""

    model_config = ConfigDict(
        json_schema_extra={
            "example": {
                "file_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz_0123456789-ab",
                "job_id": "3f2b8c1e-5d47-4a69-9e0b-7c1d2f3a4b5c",
            }
        }
    )

    file_id: str = Field(description="Google Drive id of the launched CSV file.")
    job_id: str = Field(description="Id of the published job; each launch has a new one.")
