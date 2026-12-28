"""ADR-0063: a farm's time zone is the IANA name of a place, or it is not stated."""

from __future__ import annotations

import pytest
from api.api_models import FarmCreateRequest
from pydantic import ValidationError

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(("given", "kept"), [("Asia/Aden", "Asia/Aden"), ("", None), (None, None)])
def test_a_farm_states_its_zone_or_leaves_it_open(given, kept):
    assert FarmCreateRequest(name="farm", timezone=given).timezone == kept
    assert FarmCreateRequest(name="farm").timezone is None


@pytest.mark.parametrize("given", ["+03:00", "UTC", "Etc/GMT-3", "asia/aden ", "Asia/Sanaa"])
def test_a_name_no_clock_can_be_read_from_is_refused_when_it_is_written(given):
    with pytest.raises(ValidationError, match="Asia/Aden"):
        FarmCreateRequest(name="farm", timezone=given)
