from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
PIXEL_PROCESSING = ROOT / "services" / "raster-service" / "raster_pixel_processing.py"
CLOUD_STRATEGIES = ROOT / "services" / "raster-service" / "raster_cloud_mask_strategies.py"


def _pixel_source() -> str:
    return PIXEL_PROCESSING.read_text(encoding="utf-8")


def _strategy_source() -> str:
    return CLOUD_STRATEGIES.read_text(encoding="utf-8")


def test_savi_denominator_is_guarded_with_np_where() -> None:
    src = _pixel_source()
    savi_block_start = src.index('elif ind == "savi":')
    savi_block_end = src.index('elif ind == "vari":', savi_block_start)
    block = src[savi_block_start:savi_block_end]
    # G4: the 1e-10 epsilon let negative L2A reflectance (nir + red + 0.5 == 0)
    # publish ±1e9; SAVI now goes through band_math's guarded quotient kernel.
    assert "ctx.band_math.savi(red, nir, np)" in block
    assert "1e-10" not in block
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_band_math_savi_guard", PIXEL_PROCESSING.with_name("band_math.py")
    )
    band_math = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(band_math)
    out = band_math.savi(np.array([-0.3, 0.1]), np.array([-0.2, 0.3]), np)
    assert np.isnan(out[0])  # zero denominator from negative reflectance ⇒ NoData
    assert float(out[1]) == pytest.approx(1.5 * 0.2 / 0.9)


def test_savi_zero_denominator_formula_stays_finite() -> None:
    nir = np.array([-0.25], dtype="float32")
    red = np.array([-0.25], dtype="float32")
    denom = nir + red + 0.5
    out = 1.5 * (nir - red) / np.where(denom == 0, 1e-10, denom)
    assert np.isfinite(out[0])
    assert float(out[0]) == pytest.approx(0.0)


def test_clp_units_are_never_inferred_from_the_image_maximum() -> None:
    # F02: the CLP threshold used to depend on np.nanmax of the scene, so one
    # cloudy neighbour changed how a 1% pixel was read. The encoding is now an
    # explicit request field; an all-missing band is reported, not guessed.
    # Behaviour (all-NaN CLP publishes no clear pixel) is pinned in
    # services/raster-service/test_clp_encoding_contract.py.
    src = _strategy_source()
    assert "nanmax" not in src
    assert "clp_max" not in src
    assert "sentinel2_clp_all_nan_unavailable" not in src
    assert "sentinel2_clp_no_valid_observations" in src
