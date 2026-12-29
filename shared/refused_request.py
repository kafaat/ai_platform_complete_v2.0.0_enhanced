"""FastAPI's answer to a refused request, for a value that cannot be repeated in it.

The framework repeats the value sent. NaN, Infinity or half of a surrogate pair cannot be written as
JSON, and a value nested thousands of levels cannot be walked: a refused request then ended in a 500.
Those answers leave the values out. Every answer names at most ``MAX_ERRORS`` faults, so that a list
of thousands of bad values is not answered with one line for each.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

MAX_ERRORS = 50


async def refused_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = list(exc.errors())[:MAX_ERRORS]
    try:
        return JSONResponse({"detail": jsonable_encoder(errors)}, status_code=422)
    except (ValueError, RecursionError):
        plain = [{key: error[key] for key in ("type", "loc", "msg")} for error in errors]
        return JSONResponse({"detail": plain}, status_code=422)
