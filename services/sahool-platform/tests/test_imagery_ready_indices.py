"""A day with one product ready and another waiting shows a thumbnail only of the ready one."""

import pytest
from api.routers.field_workspace_imagery import _products

pytestmark = pytest.mark.unit
STORED = ["ndvi", "truecolor"]


@pytest.mark.parametrize(
    ("answer", "ready"),
    [
        ({"has_cog": True, "ready_indices": ["ndvi"]}, ["ndvi"]),
        ({"has_cog": True, "ready_indices": ["truecolor", "ndvi"]}, STORED),
        ({"has_cog": True, "ready_indices": []}, []),
        ({"has_cog": True, "ready_indices": ["evi"]}, []),
        ({"has_cog": True, "ready_indices": "truecolor"}, []),
        ({"has_cog": True, "ready_indices": None}, []),
        ({"has_cog": False, "ready_indices": ["ndvi"]}, []),
        ({"has_cog": "false"}, []),
        ({"has_cog": True}, STORED),
    ],
)
def test_only_a_ready_product_counts(answer, ready):
    assert _products({"indices": STORED, **answer}) == (STORED, ready)


def test_a_day_without_products_has_none_ready():
    assert _products({"has_cog": True, "indices": None}) == ([], [])
