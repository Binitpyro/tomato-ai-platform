"""One way to fail: every error a caller sees has OpenAI's shape.

{"error": {"message": "...", "type": "...", "code": "..."}}
"""

import json
import logging
import traceback
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

log = logging.getLogger(__name__)

# code -> (HTTP status, type). Callers match on `code`; the OpenAI SDK picks its exception class
# from the status.
CODES: dict[str, tuple[int, str]] = {
    "invalid_request": (400, "invalid_request_error"),
    "invalid_api_key": (401, "invalid_request_error"),
    "not_found": (404, "invalid_request_error"),
    "blocked_topic": (400, "invalid_request_error"),
    "schema_validation_failed": (422, "invalid_response_error"),
    "rate_limit_exceeded": (429, "rate_limit_exceeded"),
    # OpenAI reports an empty wallet as insufficient_quota, so it goes in `type` and our own
    # more precise name in `code`.
    "budget_exceeded": (429, "insufficient_quota"),
    "provider_unavailable": (502, "api_error"),
    "internal_error": (500, "api_error"),
}


class GatewayError(Exception):
    """Raise this anywhere in a service; the handler below turns it into the response."""

    def __init__(self, code: str, message: str, headers: dict[str, str] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status, self.type = CODES[code]
        self.headers = dict(headers or {})
        if self.status == 429:
            # The OpenAI SDK retries a 429 by itself, sleeping up to a minute first. Our limits
            # are deliberate, so tell it to show the caller the error at once.
            self.headers.setdefault("x-should-retry", "false")

    def body(self) -> dict[str, Any]:
        return {"error": {"message": self.message, "type": self.type, "code": self.code}}

    def sse(self) -> str:
        """The same error as a stream event, for failures after streaming has started."""
        return f"data: {json.dumps(self.body(), ensure_ascii=False)}\n\n"


def _is_not_a_crash_report(record: logging.LogRecord) -> bool:
    return not record.getMessage().startswith("Exception in ASGI application")


def install_error_handlers(app: FastAPI) -> None:
    # Starlette raises an unexpected exception again after our handler, and uvicorn then logs its
    # message too, which may quote a prompt. on_crash below logs everything except the message.
    logging.getLogger("uvicorn.error").addFilter(_is_not_a_crash_report)

    async def on_gateway_error(_: Request, exc: GatewayError) -> JSONResponse:
        return JSONResponse(exc.body(), status_code=exc.status, headers=exc.headers)

    async def on_bad_body(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Name the field and the problem, never the value: it could hold personal data.
        first = exc.errors()[0]
        field = ".".join(str(part) for part in first["loc"] if part != "body")
        message = f"{field}: {first['msg']}" if field else first["msg"]
        return await on_gateway_error(request, GatewayError("invalid_request", message))

    async def on_http_error(request: Request, exc: HTTPException) -> JSONResponse:
        code = "not_found" if exc.status_code == 404 else "invalid_request"
        error = GatewayError(code, str(exc.detail), dict(exc.headers or {}))
        error.status = exc.status_code  # keep 405 and friends as they are
        return await on_gateway_error(request, error)

    async def on_crash(request: Request, exc: Exception) -> JSONResponse:
        code_lines = "".join(traceback.format_tb(exc.__traceback__))
        log.error("unhandled %s on %s\n%s", type(exc).__name__, request.url.path, code_lines)
        message = "The server had an error. Please retry."
        headers = getattr(exc, "headers", None)  # the gateway leaves the request id there
        return await on_gateway_error(request, GatewayError("internal_error", message, headers))

    app.add_exception_handler(GatewayError, on_gateway_error)
    app.add_exception_handler(RequestValidationError, on_bad_body)
    app.add_exception_handler(HTTPException, on_http_error)
    app.add_exception_handler(Exception, on_crash)
