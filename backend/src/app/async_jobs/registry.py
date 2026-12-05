"""
The handler of each job type, used by the worker routes only.

Not in `async_jobs/__init__.py`: a service that imports a payload would load every handler.
"""

from collections.abc import Awaitable, Callable

from ..globals.enum import JobType
from ..globals.job_message import JobMessage
from ..globals.response import ApiResponse
from .prospect_leads import prospect_leads

# Returns None when its attempts are exhausted.
type Handler = Callable[[JobMessage], Awaitable[ApiResponse | None]]

HANDLERS: dict[JobType, Handler] = {
    JobType.PROSPECT_LEADS: prospect_leads,
}
