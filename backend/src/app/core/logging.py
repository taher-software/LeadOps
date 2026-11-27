"""
Structured logging for the whole app.

Every log record is written to stdout as one JSON object per line, in the
shape Google Cloud Logging parses natively on Cloud Run:

    {"severity": "INFO", "message": "Published message 123 to ...",
     "logger": "app.gcp.pub_sub", "time": "2026-11-27T10:00:00.123456+00:00"}

Values passed through `extra=` become top-level fields, so callers can add
context without formatting it into the message:

    logger.info("Job done", extra={"job_id": job.job_id, "job_type": job.job_type})

Never put secrets or full personal data in a message or in `extra`.
"""

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any

# Attributes every LogRecord has; anything else on a record came from `extra=`.
_RECORD_ATTRIBUTES = frozenset(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}

# Extras added by uvicorn for terminal output only (ANSI colour codes).
_IGNORED_EXTRAS = frozenset({"color_message"})

# Loggers that uvicorn configures with its own handlers; they are routed to the root
# handler so that server and access logs are JSON too.
_SERVER_LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access")


class JsonFormatter(logging.Formatter):
    """Format a log record as a single-line JSON object for Cloud Logging."""

    def format(self, record: logging.LogRecord) -> str:
        entry: dict[str, Any] = {
            "severity": record.levelname,
            "message": record.getMessage(),
            "logger": record.name,
            "time": datetime.fromtimestamp(record.created, UTC).isoformat(),
        }
        if record.exc_info:
            # Cloud Error Reporting groups errors from the stack trace in the message.
            entry["message"] = f"{entry['message']}\n{self.formatException(record.exc_info)}"
        for key, value in vars(record).items():
            if key not in _RECORD_ATTRIBUTES and key not in _IGNORED_EXTRAS and not key.startswith("_"):
                entry[key] = value
        return json.dumps(entry, default=str, ensure_ascii=False)


def configure_logging(level: str = "INFO") -> None:
    """
    Send every log record to stdout as JSON, at `level` and above.

    Safe to call more than once: the root handlers are replaced, not added to.

    Args:
        level: Minimum level name (`DEBUG`, `INFO`, `WARNING`, `ERROR`, `CRITICAL`).

    Raises:
        ValueError: If `level` is not a known level name.
    """
    numeric_level = logging.getLevelName(level.upper())
    if not isinstance(numeric_level, int):
        raise ValueError(f"Unknown log level: {level!r}")

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(numeric_level)

    for name in _SERVER_LOGGERS:
        server_logger = logging.getLogger(name)
        server_logger.handlers = []
        server_logger.propagate = True
