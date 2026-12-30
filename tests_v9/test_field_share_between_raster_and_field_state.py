"""An image whose share of the field is unknown or too small gives the field state no value.

raster-service withholds the value; the platform's engine accepts a value that comes without a
share, so it relies on that. These cases read a real image through raster's own route, answer it as
JSON to the platform's own client, and look at the composed state.
"""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
import rasterio

from tests_v9 import service_module

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
FIELD, TENANT, TOKEN = (
    "f-share",
    "00000000-0000-4000-8000-0000000000f5",
    "service-token-of-the-test",
)
IMAGES = {"ndvi": 0.62, "ndre": 0.41, "ndsi": 0.3, "bsi": 0.35, "si": 0.4}


@pytest.fixture
def services(monkeypatch, tmp_path):
    # Several services have a `routers` package, and the one imported first hides the others.
    service_module.purge_generic_modules()
    for service in ("sahool-platform", "raster-service"):
        monkeypatch.syspath_prepend(str(ROOT / "services" / service))
    import db_persist
    import layer_lookup
    from api import raster_service_client
    from core import agronomic_state_engine as engine
    from core import field_intelligence_adapters as adapters
    from core import field_intelligence_coordinator as coordinator
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from routers import observability

    # The images here are files, not catalogue rows: there is no row to ask about after reading.
    monkeypatch.setattr(db_persist, "DATABASE_URL", "")
    for module in (observability, layer_lookup):
        assert Path(module.__file__).resolve().is_relative_to(ROOT / "services" / "raster-service")
    assert Path(engine.__file__).resolve().is_relative_to(ROOT / "services" / "sahool-platform")

    day = (datetime.now(UTC) - timedelta(days=1)).date().isoformat()

    def image(name, bands, units=None):
        path = tmp_path / f"{name}.tif"
        shape = {"width": 8, "height": 8, "count": len(bands), "dtype": "float32", "nodata": -9999}
        place = {"crs": "EPSG:32638", "transform": rasterio.Affine(10, 0, 4e5, 0, -10, 1.7e6)}
        with rasterio.open(path, "w", driver="GTiff", **shape, **place) as out:
            for number, value in enumerate(bands, 1):
                out.write(np.full((8, 8), value, "float32"), number)
            if units:
                out.units = units
                out.descriptions = ("VV", "VH")
        return str(path)

    files = {name: image(name, [value]) for name, value in IMAGES.items()}
    files["rvi"] = image("rvi", [0.2, 0.05], ("linear", "linear"))

    def ask(coverage, older=lambda answer: answer, each=None, **changes):
        async def resolve(field_id, index, _date, **_kwargs):
            if field_id != FIELD or index not in files:
                return None
            layer = {"field_id": FIELD, "index": index, "cog_url": files[index]}
            layer |= {"acquisition_date": day, "cloud_pct": 0.0, "valid_pixel_ratio": 1.0}
            layer |= {"qa_mask_version": "sentinel2_scl/1", **coverage, **changes}
            return layer | (each or {}).get(index, {})

        for module in (observability, layer_lookup):
            monkeypatch.setattr(module, "resolve_field_layer", resolve)
        monkeypatch.setattr(observability, "AGENT_TOKEN", TOKEN)
        app = FastAPI()
        app.include_router(observability.router)
        raster = TestClient(app)

        def over_http(path, *, tenant_id=None, params=None, timeout_s=None):
            assert tenant_id == TENANT
            answer = raster.get(path, params=params, headers={"X-Agent-Token": TOKEN})
            answer.raise_for_status()
            return older(answer.json())

        monkeypatch.setattr(raster_service_client, "raster_get_json_sync", over_http)

        class Request:
            field_id, tenant_id, lat, lon = FIELD, TENANT, 15.3, 44.2

        read = adapters.sensing_adapter(Request())
        collected = coordinator.CollectorResult(raw={"sensing": read} if read else {})
        signals = coordinator.normalize_signals(collected)
        return read, signals, engine.compose_field_state(FIELD, signals)

    yield ask
    service_module.purge_generic_modules()


UNKNOWN = [{}, {"field_coverage": None}, {"field_coverage": {}}]
UNKNOWN += [{"field_coverage": {"valid_pixel_ratio": v}} for v in (None, "much", 1.7, -0.1)]


WHOLE = {"field_coverage": {"valid_pixel_ratio": 1.0}}
TOO_SMALL = {"field_coverage": {"valid_pixel_ratio": 0.59}}


@pytest.mark.parametrize("coverage", [*UNKNOWN, TOO_SMALL])
def test_no_value_without_a_measured_share_reaches_the_field_state(services, coverage):
    read, signals, state = services(coverage)
    assert not {*IMAGES, "rvi"} & {*read}
    assert not {*IMAGES, "rvi"} & {s.source for s in signals}
    assert state.confidence == "none"
    assert not {"crop_vigor", "lai", "salinity_risk"} & {*state.operational_truths}
    known = coverage == TOO_SMALL
    reason = "valid_pixel_share_below_minimum" if known else "valid_pixel_share_not_measured"
    assert read["evidence_insufficient_reasons"] == [reason]


@pytest.mark.parametrize("rectangle", [None, float("nan"), 1.7, 0])
def test_the_share_of_the_field_is_not_enough_without_that_of_the_image(services, rectangle):
    read, _signals, state = services(WHOLE, valid_pixel_ratio=rectangle)
    assert not {*IMAGES, "rvi"} & {*read}
    assert state.confidence == "none"


def test_the_answer_tells_the_smallest_share_of_the_values_it_gives(services):
    share = {"field_coverage": {"valid_pixel_ratio": 0.7}}
    refused = {"field_coverage": {"valid_pixel_ratio": 0.2}}
    read, signals, _state = services(WHOLE, each={"ndre": share, "bsi": refused})
    assert "bsi" not in read
    assert read["field_coverage"] == 0.7
    shares = {s.source: s.field_coverage for s in signals if s.source in ("ndvi", "ndre")}
    assert shares == {"ndvi": 1.0, "ndre": 0.7}


def test_an_accepted_image_arrives_with_its_share(services):
    share = {"field_coverage": {"valid_pixel_ratio": 0.6}}
    read, signals, state = services(share)
    assert {*IMAGES, "rvi"} <= {*read}
    shares = {s.source: s.field_coverage for s in signals if s.source in {*IMAGES, "rvi"}}
    assert shares == dict.fromkeys({*IMAGES, "rvi"}, 0.6)
    assert "crop_vigor" in state.operational_truths
    assert state.confidence != "none"


SHARE = "field_valid_pixel_ratio"


def _without_share(answer):
    each = {k: {n: v for n, v in e.items() if n != SHARE} for k, e in answer["evidence"].items()}
    return {k: v for k, v in answer.items() if k != SHARE} | {"evidence": each}


def _without_evidence(answer):
    return {k: v for k, v in answer.items() if k not in (SHARE, "evidence")}


@pytest.mark.parametrize("older", [_without_share, _without_evidence])
def test_the_values_of_an_older_raster_that_tells_no_share_are_not_used(services, older):
    """They arrive, since that service did not withhold them; the platform takes none on trust."""
    read, _signals, state = services({"field_coverage": {"valid_pixel_ratio": 0.9}}, older=older)
    assert {*IMAGES, "rvi"} <= {*read}
    used = {"crop_vigor", "lai", "bare_soil_index", "spectral_salinity"}
    assert not used & {*state.operational_truths}
    assert state.confidence == "none"
    assert {f"{k} (not current)" for k in (*IMAGES, "rvi")} <= {*state.missing_signals}


@pytest.mark.parametrize("current", [True, False])
def test_a_soil_reading_that_is_no_longer_current_gives_no_salinity(monkeypatch, current):
    """K46 of lab receipt 2118-v2: what is said of an image holds for a soil reading too."""
    monkeypatch.syspath_prepend(str(ROOT / "services" / "sahool-platform"))
    from core.agronomic_state_engine import SignalInput, compose_field_state

    observed = datetime.now(UTC).isoformat()
    soil = SignalInput(source="soil_ec", value=9.0, observed_at=observed, current=current)
    state = compose_field_state(FIELD, [soil])
    assert ("salinity_risk" in state.operational_truths) is current
    assert ("soil_ec (not current)" in state.missing_signals) is not current
    assert (state.confidence == "none") is not current
