"""Types for request fields that a weather product repeats in its answer."""

from __future__ import annotations

import json
from typing import Annotated

from pydantic import AfterValidator, Field

_MAX_DEPTH = 64


def _writable(value):
    """Refuse what an accepted request could not repeat in its answer: that ended in a 500.

    JSON reads NaN, half of a surrogate pair and thousands of levels; the answer cannot write them."""
    level = [value]
    for _ in range(_MAX_DEPTH + 1):  # the last one finds what is inside the deepest
        level = [
            inner
            for item in level
            if isinstance(item, (dict, list))
            for inner in (item.values() if isinstance(item, dict) else item)
        ]
        if not level:
            break
    else:
        raise ValueError(f"more than {_MAX_DEPTH} levels")
    try:
        json.dumps(value, allow_nan=False, ensure_ascii=False).encode()
    except ValueError:  # UnicodeEncodeError is one
        raise ValueError("holds a value that JSON cannot write") from None
    return value


# For fields that a weather product repeats or calculates with. Numbers keep the framework's reading
# of text and bool: only Et0Number is strict.
FiniteNumber = Annotated[float, Field(allow_inf_nan=False)]
WritableText = Annotated[str, AfterValidator(_writable)]
WritableMetadata = Annotated[dict, AfterValidator(_writable)]
