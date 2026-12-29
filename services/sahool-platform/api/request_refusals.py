"""The answer to a request that fails validation."""

from __future__ import annotations

from fastapi import Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response


async def refused_request(request: Request, exc: RequestValidationError) -> Response:
    """FastAPI's 422. It repeats the value sent, and NaN or Infinity cannot be written as JSON:
    that turned a refused number into a 500, so those answers leave the value out. So does the
    answer to a value nested too deep to repeat."""
    try:
        return await request_validation_exception_handler(request, exc)
    except (ValueError, RecursionError):
        errors = [{key: error[key] for key in ("type", "loc", "msg")} for error in exc.errors()]
        return JSONResponse({"detail": errors}, status_code=422)
