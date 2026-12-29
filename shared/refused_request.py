"""FastAPI's answer to a refused request, for a value that cannot be repeated in it.

The framework repeats the value sent. NaN, Infinity or half of a surrogate pair cannot be written as
JSON, and a value nested thousands of levels cannot be walked: a refused request then ended in a 500.
Those answers leave the values out, and so does one that would repeat a long body for each fault.
Every answer names at most ``MAX_ERRORS`` faults, so that a list of thousands of bad values is not
answered with one line for each.
"""

from __future__ import annotations

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

MAX_ERRORS = 50
MAX_BYTES = 64 * 1024
# Names in the path are the sender's own text, and a message may quote it.
_MAX_TEXT = 200
_MAX_STEPS = 20


def _short(value):
    if not isinstance(value, str):
        return value
    return value[:_MAX_TEXT].encode("utf-8", "replace").decode()


async def refused_request(_request: Request, exc: RequestValidationError) -> JSONResponse:
    errors = list(exc.errors())[:MAX_ERRORS]
    try:
        answer = JSONResponse({"detail": jsonable_encoder(errors)}, status_code=422)
        if len(answer.body) <= MAX_BYTES:
            return answer
    except (ValueError, RecursionError):
        pass
    plain = [
        {
            "type": error["type"],
            "loc": [_short(step) for step in error["loc"][:_MAX_STEPS]],
            "msg": _short(error["msg"]),
        }
        for error in errors
    ]
    return JSONResponse({"detail": plain}, status_code=422)
