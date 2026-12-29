"""Shared finite agronomic numbers and JSON-safe descriptions of rejected input.

Numeric strings retain Pydantic's existing coercion at HTTP boundaries. Booleans
are never measurements. Pure kernels also check their inputs because jobs and
internal callers can bypass request models.
"""

from __future__ import annotations

import math
from typing import Annotated

from pydantic import BaseModel, BeforeValidator, FiniteFloat, ValidationError, model_validator

# The lowest application efficiency (stored/pumped, a fraction) taken as a record of a real field.
# A judgement, not a published limit: it is far below the lowest method profile here, 55 % for flood
# (services/sahool-platform/api/irrigation_method.py), so a poor field still passes. Below it the
# likelier reading is a typing error: "0.8" entered as a percentage would pump 125 times the refill.
MIN_APPLICATION_EFFICIENCY = 0.20


class NumericInputError(ValueError):
    """An input or calculated quantity cannot be represented as a finite number."""


def finite_number(value: object, field: str) -> float:
    """Check before arithmetic, without treating a boolean or NaN as zero."""
    if isinstance(value, bool):
        raise NumericInputError(f"{field} must be a finite number, not a boolean")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise NumericInputError(f"{field} must be a finite number") from None
    if not math.isfinite(number):
        raise NumericInputError(f"{field} must be a finite number")
    return number


def validate_optional_numbers(**values: object) -> None:
    """Validate every supplied quantity, including ones unused by a policy branch."""
    for field, value in values.items():
        if value is not None:
            finite_number(value, field)


def validate_finite_result(value: object, field: str = "result") -> None:
    """Prevent arithmetic overflow from escaping in a recommendation/evidence tree."""
    if isinstance(value, dict):
        for name, item in value.items():
            validate_finite_result(item, f"{field}.{name}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            validate_finite_result(item, f"{field}[{index}]")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        finite_number(value, field)


def json_safe_numeric_evidence(value: object) -> object:
    """Describe rejected non-finite numbers as text; never reuse them in calculations."""
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)
    if isinstance(value, dict):
        return {key: json_safe_numeric_evidence(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe_numeric_evidence(item) for item in value]
    return value


def _reject_boolean(value: object) -> object:
    if isinstance(value, bool):
        raise ValueError("a boolean is not a numeric measurement")
    return value


FiniteNumber = Annotated[FiniteFloat, BeforeValidator(_reject_boolean)]
FiniteInteger = Annotated[int, BeforeValidator(_reject_boolean)]


# Each error repeats its whole path: thousands of them in one deep body made a reply of 30 MB.
_MAX_NONFINITE_ERRORS = 50
# And the path is the sender's own text: 50 errors under one name of 60 KB made one of 3 MB.
_MAX_PATH_STEPS = 20
_MAX_NAME_LENGTH = 100


class FiniteNumericInput(BaseModel):
    """Reject raw non-finite input with JSON-safe Pydantic error evidence.

    FiniteNumber rejects numeric strings such as "NaN" after coercion. This
    precheck also covers 1e309 and raw NaN/Infinity accepted by the JSON parser:
    echoing those floats in a validation error would break FastAPI's JSON 422.
    It looks into supplied containers before their type/range validation.
    """

    @model_validator(mode="before")
    @classmethod
    def reject_nonfinite_numbers(cls, data):
        errors = []
        # Missing-field/type errors can echo the entire payload, including an
        # unknown field or a non-object body. Inspect it before those errors.
        # A list of what is left, not recursion: a body nested deeper than the
        # interpreter's stack is still a request to answer.
        left = [(data, None)]
        while left and len(errors) < _MAX_NONFINITE_ERRORS:
            value, path = left.pop()
            if isinstance(value, dict):
                left.extend((item, (path, name)) for name, item in reversed(value.items()))
            elif isinstance(value, (list, tuple)):
                left.extend((value[i], (path, i)) for i in range(len(value) - 1, -1, -1))
            elif isinstance(value, float) and not math.isfinite(value):
                location = []
                while path is not None:
                    path, step = path
                    location.append(step if isinstance(step, int) else str(step)[:_MAX_NAME_LENGTH])
                loc = tuple(reversed(location))[:_MAX_PATH_STEPS]
                errors.append({"type": "finite_number", "loc": loc, "input": repr(value)})
        if errors:
            raise ValidationError.from_exception_data(cls.__name__, errors)
        return data
