from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Health(BaseModel):
    """Liveness of the API process."""

    model_config = ConfigDict(json_schema_extra={"example": {"status": "ok"}})

    status: Literal["ok"] = Field(default="ok", description="Always `ok` when the process answers.")
