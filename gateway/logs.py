"""Structured logs: one JSON object per line on stdout, each tagged with its request id.

Prompts, answers and API keys are never logged. A log line describes a request (who, which
provider, how long, how many tokens, what it cost), not what was said in it.
"""

import json
import logging
import sys
import time
from contextvars import ContextVar
from functools import lru_cache

# json.dumps with custom separators builds a new encoder on every call; reuse one instead.
to_json = json.JSONEncoder(separators=(",", ":"), default=str).encode

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)


@lru_cache(maxsize=2)
def _utc(second: int) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime(second))


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        out = {
            "ts": f"{_utc(int(record.created))}.{int(record.msecs):03d}Z",
            "level": record.levelname.lower(),
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if rid := request_id_var.get():
            out["request_id"] = rid
        out.update(getattr(record, "fields", {}))
        if record.exc_info:
            out["exception"] = self.formatException(record.exc_info)
        return to_json(out)


class TextFormatter(logging.Formatter):
    """Easier to read in a terminal: the message, then key=value pairs."""

    def __init__(self) -> None:
        super().__init__("%(asctime)s %(levelname)s %(name)s: %(message)s")

    def formatMessage(self, record: logging.LogRecord) -> str:
        fields = {"request_id": request_id_var.get(), **getattr(record, "fields", {})}
        extra = " ".join(f"{k}={v}" for k, v in fields.items() if v is not None)
        return f"{super().formatMessage(record)} {extra}".rstrip()


def setup_logging(level: str = "INFO", fmt: str = "json") -> None:
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter() if fmt == "json" else TextFormatter())
    logger = logging.getLogger("gateway")
    logger.handlers = [handler]
    logger.setLevel(level.upper())
    logger.propagate = False
