from enum import StrEnum


class Status(StrEnum):
    """Outcome of an API call, carried in every `ApiResponse`."""

    SUCCESS = "success"
    FAILED = "failed"
