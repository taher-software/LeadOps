from pydantic import BaseModel, ConfigDict, Field


class ProspectionStart(BaseModel):
    """Request to launch the prospection of one leads file."""

    model_config = ConfigDict(
        json_schema_extra={"example": {"file_id": "1AbCdEfGhIjKlMnOpQrStUvWxYz_0123456789-ab"}}
    )

    file_id: str = Field(
        min_length=1,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="Google Drive id of the CSV file holding the leads to prospect.",
    )
