from pydantic import BaseModel


class Error(BaseModel):
    """Error details returned in a failed `ApiResponse`."""

    type: str
    message: str
    detail: str | None = None


class FunctionalJobError(Exception):
    """A job cannot succeed, even if retried. Its message is returned: no personal data in it."""
