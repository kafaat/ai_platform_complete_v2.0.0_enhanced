"""Only a complete known name gives a zone. A guess from part of a sentence never does."""

import pytest
from api.agro_climate_zones import identify_zone_v2

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "place,zone",
    [
        ("الجوف", "inland_desert"),
        ("محافظة الجوف", "inland_desert"),
        ("محافظة صنعاء", "central_highlands"),
        ("تعز، المخا", "tihama"),
        ("يافع، لحج", "western_highlands"),
    ],
)
def test_a_complete_name_resolves(place, zone):
    out = identify_zone_v2(place)
    assert out.get("zone") == zone, out


@pytest.mark.parametrize(
    "place",
    [
        "تعز، مديرية غير معروفة",
        "محافظة الحديدة مديرية مجهولة",
        "الجوف، عدن",
        "بيت الجوف",
        "صعدة على حدود محافظة الجوف",
        "يافع، أبين",
        "الضالع - عدن",
        "الجوف، السعودية",
        "خارج محافظة صنعاء",
        "من محافظة صنعاء إلى تعز",
    ],
)
def test_anything_else_asks_instead_of_guessing(place):
    assert identify_zone_v2(place).get("supported") is False
