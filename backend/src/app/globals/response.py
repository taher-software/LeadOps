from typing import Self

from pydantic import BaseModel, ConfigDict, Field, SerializeAsAny, model_validator

from .enum import Status
from .error import Error


def _is_none(value: object) -> bool:
    return value is None


class ApiResponse(BaseModel):
    """
    Envelope for every API response.

    A success carries `data` (optional) and never `error`; a failure carries
    `error` and never `data`. Whichever of the two is empty is left out of
    the serialized response, but stays readable as `None` on the object.
    """

    model_config = ConfigDict(use_enum_values=True, validate_default=True)

    status: Status = Status.SUCCESS
    # `bool` comes first so `True` isn't coerced to `1.0` by the numeric arms.
    # `SerializeAsAny` makes a model assigned to `data` serialize with its own
    # fields instead of collapsing to `{}` through the bare `BaseModel` schema.
    data: bool | int | float | str | list | dict | SerializeAsAny[BaseModel] | None = Field(
        default=None, exclude_if=_is_none
    )
    error: Error | None = Field(default=None, exclude_if=_is_none)

    @model_validator(mode="after")
    def _check_status_matches_content(self) -> Self:
        if self.status == Status.FAILED:
            if self.error is None:
                raise ValueError("a failed response must include an error")
            if self.data is not None:
                raise ValueError("a failed response must not include data")
        elif self.error is not None:
            raise ValueError("a successful response must not include an error")
        return self
