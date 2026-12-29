"""A seed source is judged on percentages that can exist."""

import pytest
from api.api_models import SeedSourceRequest
from api.seed_and_practices import evaluate_seed_source
from pydantic import ValidationError

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("field", ["purity_pct", "germination_pct"])
@pytest.mark.parametrize("value", [101, 100.01, -1, float("nan"), float("inf")])
def test_an_impossible_percentage_is_refused(field, value):
    with pytest.raises(ValidationError):
        SeedSourceRequest(certified=True, **{field: value})


def test_the_ends_of_the_range_and_a_missing_test_are_accepted():
    for value in (0, 100, None):
        SeedSourceRequest(certified=True, purity_pct=value, germination_pct=value)


def test_a_certificate_without_a_test_says_what_is_missing():
    flags = " ".join(evaluate_seed_source(True)["flags_ar"])
    assert "النقاوة" in flags and "الإنبات" in flags
    tested = " ".join(evaluate_seed_source(True, 99, 90)["flags_ar"])
    assert "لم تُذكر" not in tested
