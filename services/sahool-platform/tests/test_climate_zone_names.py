"""A district written beside its one-region governorate resolves; a guess never does."""

import pytest
from api.agro_climate_zones import identify_zone_v2

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "place,zone",
    [
        ("الجوف", "inland_desert"),
        ("الجوف، الحزم", "inland_desert"),
        ("مديرية الحزم محافظة الجوف", "inland_desert"),
        ("محافظة صنعاء مديرية بني حشيش", "central_highlands"),
        ("مأرب - الوادي", "inland_desert"),
    ],
)
def test_governorate_beside_its_district(place, zone):
    out = identify_zone_v2(place)
    assert out.get("zone") == zone, out


@pytest.mark.parametrize(
    "place", ["تعز، مديرية غير معروفة", "محافظة الحديدة مديرية مجهولة", "الجوف، عدن", "بيت الجوف"]
)
def test_several_regions_or_an_embedded_name_give_no_zone(place):
    assert identify_zone_v2(place).get("supported") is False
