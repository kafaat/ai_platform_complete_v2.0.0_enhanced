"""Evidence quality that nobody measured is shown as not measured, never as 0%.

AI-EVIDENCE-QUALITY-STRUCTURAL-ZERO-01. The advisor scores evidence quality only from a
canonical product (soil, weather, spectral) that declares a usable numeric ``confidence``.
No product owner emits one today: the weather adapter carries quality and provenance but no
``confidence`` (``api/weather_service_client.py``), the soil product has none, and the
spectral product keeps a categorical one inside ``water_stress``. The scorer therefore
returned 0.0 for every answer, and the chat showed "evidence quality 0%" next to hundreds of
evidence items, as if the evidence had been measured and found worthless.

The scorer's earlier test passed because it fed hand-built products that carried a number.
Here the weather product is the real owner's output, carried through the real platform
adapter and the real field-state composer, so the test sees what production sees.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any

import pytest

pytestmark = pytest.mark.unit

_ROOT = Path(__file__).resolve().parents[1]
_SERVICE = _ROOT / "services" / "weather-service"

_PROVIDER_CURRENT = {
    "temperature_2m": 33.4,
    "relative_humidity_2m": 61.0,
    "wind_speed_10m": 12.0,
    "precipitation": 0.6,
    "cloud_cover": 20,
    "surface_pressure": 1002.0,
    # The optional fields too: a reading without them carries a limitation and would not
    # be the cleanest product the owner can emit.
    "wind_direction_10m": 210,
    "wind_gusts_10m": 20.0,
    "weather_code": 1,
    "is_day": 1,
    "time": "2026-08-27T09:00",
}


@pytest.fixture(scope="module")
def owner_weather_view() -> dict[str, Any]:
    """The weather service's own current view, not a hand-written response."""
    sys.path.insert(0, str(_SERVICE))
    from canonical_weather_state import build_canonical_weather_state, current_view
    from open_meteo import normalize_current

    observation = normalize_current(_PROVIDER_CURRENT, lat=24.7, lon=46.7)
    state = build_canonical_weather_state(
        lat_deg=24.7, valid_time=observation.get("time"), current_observation=observation
    )
    view = current_view(state)
    assert view["quality_status"] == "validated", "the producer gave no clean reading"
    return view


def _field_state_from_owner(view: dict[str, Any], monkeypatch) -> dict[str, Any]:
    from api import weather_service_client as client
    from core.canonical_field_state import compose_canonical_field_state

    async def _owner_response(path, **_kwargs):
        assert path == "/v1/weather/current"
        return view

    monkeypatch.setattr(client, "weather_get_json", _owner_response)
    weather = asyncio.run(client.get_canonical_field_weather(24.7, 46.7, tenant_id="t-1"))
    assert weather is not None, "the platform adapter dropped a valid owner reading"
    return compose_canonical_field_state(
        field_id="fld_1", season_id=None, as_of_time="2026-08-27T09:00:00Z", weather=weather
    ).to_dict()


def test_a_real_validated_weather_reading_is_not_measured_rather_than_zero(
    owner_weather_view, monkeypatch
) -> None:
    from services.ai_agronomist import ai_evidence_runtime as runtime

    field_state = _field_state_from_owner(owner_weather_view, monkeypatch)
    weather = field_state["weather"]
    # The product is usable evidence: validated and limitation-free...
    assert weather["quality_status"] == "validated"
    assert not weather["limitations"]
    # ...but its owner declares no numeric confidence, so nothing was measured.
    assert "confidence" not in weather

    score, unscored = runtime._confidence_assessment(field_state)

    assert score is None, f"unmeasured evidence quality was reported as {score!r}"
    assert unscored["weather"] == "no_numeric_confidence"
    assert unscored["soil"] == "product_absent"
    assert unscored["spectral"] == "product_absent"
    assert runtime._confidence_from_payloads({}, {}, field_state) is None


def test_the_spectral_products_categorical_confidence_is_not_a_score() -> None:
    from core.crop_intelligence.spectral import build_canonical_spectral_state

    from services.ai_agronomist import ai_evidence_runtime as runtime

    spectral = build_canonical_spectral_state(
        ndvi=0.62,
        ndre=0.31,
        ndmi=0.18,
        msi=0.9,
        quality_status="validated",
        temporal_compatible=True,
        acquisition_date="2026-08-26",
    )
    # Its confidence is a word inside water_stress, not a top-level number.
    assert isinstance(spectral["water_stress"]["confidence"], str)
    state = {"schema_version": "canonical_field_state.v1", "spectral": spectral}

    score, unscored = runtime._confidence_assessment(state)

    assert score is None
    assert unscored["spectral"] in {"no_numeric_confidence", "limitations_declared"}


def test_a_declared_zero_stays_a_measured_zero() -> None:
    from services.ai_agronomist import ai_evidence_runtime as runtime

    state = {
        "schema_version": "canonical_field_state.v1",
        "weather": {"quality_status": "validated", "confidence": 0},
    }
    score, unscored = runtime._confidence_assessment(state)

    assert score == 0.0 and score is not None
    assert "weather" not in unscored


def test_each_reason_names_why_a_product_did_not_count() -> None:
    from services.ai_agronomist import ai_evidence_runtime as runtime

    state = {
        "schema_version": "canonical_field_state.v1",
        "soil": {"quality_status": "unknown", "confidence": 0.9},
        "weather": {"quality_status": "validated", "confidence": 0.9, "limitations": ["stale"]},
        "spectral": {"quality_status": "verified", "confidence": 1.5},
    }
    assert runtime._confidence_assessment(state) == (
        None,
        {
            "soil": "quality_not_validated",
            "weather": "limitations_declared",
            "spectral": "confidence_out_of_range",
        },
    )
    assert runtime._confidence_assessment({"validity": "insufficient"}) == (
        None,
        {"field_state": "not_canonical_field_state"},
    )


def test_not_measured_reaches_the_envelope_as_unavailable_and_asks_for_review() -> None:
    from services.ai_agronomist import advisory_contract

    envelope = advisory_contract.build_advisory_envelope(
        {"answer_ar": "x", "confidence": None, "evidence_ids": ["e1"]}
    )

    assert envelope["confidence"] is None
    assert "confidence_unavailable" in envelope["limitations"]
    assert envelope["requires_human_review"] is True


def test_the_advice_event_leaves_unmeasured_confidence_out(monkeypatch) -> None:
    """Sent as absent, so a platform that predates nullable confidence still accepts it."""
    from services.ai_agronomist import ai_evidence_runtime as runtime

    sent: list[dict[str, Any]] = []

    class _Response:
        status_code = 200

        @staticmethod
        def json() -> dict[str, Any]:
            return {"persisted": True}

    class _Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def post(self, _url, *, json, **_kwargs):
            sent.append(json)
            return _Response()

    monkeypatch.setattr(runtime, "AGENT_TOKEN", "unit-credential")
    monkeypatch.setattr(runtime, "_platform_tenant_headers", lambda *_a: {"X-Sig": "s"})
    monkeypatch.setattr(runtime.httpx, "AsyncClient", _Client)

    for confidence in (None, 0.0):
        asyncio.run(
            runtime._record_ai_advice_event(
                tenant_id="t-1",
                field_id="fld_1",
                question="q",
                evidence_ids=[],
                confidence=confidence,
                selected_imagery_date=None,
                endpoint_mode="chat",
            )
        )

    assert "confidence" not in sent[0]
    assert sent[1]["confidence"] == 0.0


def test_the_platform_records_an_absent_confidence_as_not_measured() -> None:
    from api.api_models import InternalAIAdviceEventRequest

    assert InternalAIAdviceEventRequest(tenant_id="t-1", question="q").confidence is None
    assert InternalAIAdviceEventRequest(tenant_id="t-1", question="q", confidence=0).confidence == 0
