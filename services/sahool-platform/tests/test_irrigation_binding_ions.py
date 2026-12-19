"""Pure normalization contract for observed water ions (no connection substitutes)."""

from decimal import Decimal

import pytest
from api.irrigation_source_binding import _sample_ion


@pytest.mark.parametrize(
    "bad",
    [
        None,
        Decimal("NaN"),
        Decimal("Infinity"),
        Decimal("-1"),
        Decimal("1e1000"),
        Decimal("1e-1000"),
        Decimal("-1e-1000"),
        True,
    ],
)
def test_unusable_ion_remains_unknown(bad):
    assert _sample_ion(bad) is None


@pytest.mark.parametrize("observed", [Decimal("0"), Decimal("2.5")])
def test_observed_ion_is_not_imputed(observed):
    assert _sample_ion(observed) == float(observed)
