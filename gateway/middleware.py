"""Wraps every request: request id, body size cap, last-resort error handling and one log line.

This is plain ASGI rather than Starlette's BaseHTTPMiddleware, so streams pass straight
through and the log line is written when the stream really ends, not when it starts.
"""

import logging
import re
import secrets
import time

from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from gateway.errors import openai_error
from gateway.logs import request_id_var

log = logging.getLogger("gateway.request")

# Ids from clients end up in logs and headers, so only short, plain ones are accepted.
SAFE_ID = re.compile(r"[A-Za-z0-9._-]{1,128}")
QUIET_PATHS = {"/healthz", "/readyz", "/metrics"}  # polled constantly; logged at debug level


class RequestMiddleware:
    def __init__(self, app: ASGIApp, max_body_bytes: int) -> None:
        self.app = app
        self.max_body_bytes = max_body_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        sent_id = declared_length = ""
        for name, value in scope["headers"]:
            if name == b"x-request-id":
                sent_id = value.decode("latin-1")
            elif name == b"content-length":
                declared_length = value.decode("latin-1")
        request_id = sent_id if SAFE_ID.fullmatch(sent_id) else secrets.token_hex(16)
        token = request_id_var.set(request_id)
        # The endpoint adds what it learns (team, provider, tokens, cost) to this dict.
        fields: dict = {"method": scope["method"], "path": scope["path"]}
        scope.setdefault("state", {})["log_fields"] = fields
        started = time.perf_counter()
        status = 0
        received = 0

        def too_large() -> HTTPException:
            return HTTPException(413, f"Request body is over {self.max_body_bytes} bytes")

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_body_bytes:
                    raise too_large()
            return message

        async def tagged_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message["headers"].append((b"x-request-id", request_id.encode()))
            await send(message)

        try:
            if declared_length.isdigit() and int(declared_length) > self.max_body_bytes:
                exc = too_large()
                fields["error_code"] = "request_too_large"
                response = openai_error(
                    413, exc.detail, "invalid_request_error", "request_too_large"
                )
                await response(scope, receive, tagged_send)
            else:
                await self.app(scope, limited_receive, tagged_send)
        except ClientDisconnect:
            pass  # the client hung up; nobody is left to answer
        except Exception:
            log.exception("unhandled error")
            fields["error_code"] = "internal_error"
            if status:  # part of the response is already out; let the server cut the connection
                raise
            response = openai_error(500, "Internal gateway error", "server_error", "internal_error")
            await response(scope, receive, tagged_send)
        finally:
            fields["status"] = status or None  # None: the client left before an answer
            fields["duration_ms"] = round((time.perf_counter() - started) * 1000, 2)
            level = logging.DEBUG if scope["path"] in QUIET_PATHS else logging.INFO
            log.log(level, "request", extra={"fields": fields})
            request_id_var.reset(token)
