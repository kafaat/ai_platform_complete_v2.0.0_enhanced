"""Real resolver code with a declared HTTP seam double; no provider is contacted."""

import asyncio
import json

import pytest
from api import canonical_spectral_state as resolver
from api import raster_service_client as transport

pytestmark = pytest.mark.unit


def payloads():
    return {
        key: {
            "real_data": True,
            "source": "cdse",
            "date": "2026-10-27",
            "scene_id": "scene-a",
            "quality_status": "validated",
            "valid_pixel_ratio": 0.95,
            "coverage_ratio": 0.99,
            "stats": {"mean": value},
        }
        for key, value in {"ndvi": 0.5, "ndre": 0.3, "ndmi": -0.1, "msi": 1.3}.items()
    }


def install(monkeypatch, data, calls=None):
    async def fake(field_id, **kwargs):
        if calls is not None:
            calls.append((field_id, kwargs))
        result = data[kwargs["index"]]
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(transport, "get_indicator_grid", fake)


def resolve():
    return asyncio.run(
        resolver.resolve_canonical_spectral_state(tenant_id="tenant-a", field_id="field-a")
    )


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), 10**400, True, "0.5", None])
def test_invalid_master_has_no_authority(monkeypatch, bad):
    data = payloads()
    data["ndvi"]["stats"]["mean"] = bad
    install(monkeypatch, data)
    assert resolve() is None


@pytest.mark.parametrize(
    "key,value",
    [
        ("real_data", "true"),
        ("real_data", 1),
        ("source", "simulation"),
        ("quality_status", "invalid"),
        ("field_id", "different-field"),
        ("tenant_id", "different-tenant"),
    ],
)
def test_contradictory_or_fake_authority_is_rejected(monkeypatch, key, value):
    data = payloads()
    data["ndvi"][key] = value
    install(monkeypatch, data)
    assert resolve() is None


def test_each_index_keeps_its_own_date_and_scene(monkeypatch):
    data = payloads()
    data["msi"].update(scene_id="scene-b", date="2026-09-01", product_id="product-b")
    install(monkeypatch, data)
    out = resolve()
    assert {"scene-a", "scene-b", "product-b"} <= set(out["evidence_ids"])
    assert out["index_provenance"]["msi"]["acquisition_date"] == "2026-09-01"
    assert out["acquisition_date"] == "2026-10-27"  # legacy master alias, not all dates
    assert out["water_stress"]["confirmed"] is None
    assert out["water_stress"]["temporal_compatible"] is None


def test_missing_identity_is_not_filled_from_master(monkeypatch):
    data = payloads()
    del data["msi"]["scene_id"]
    install(monkeypatch, data)
    assert resolve()["index_provenance"]["msi"]["scene_id"] is None


def test_quality_is_not_inferred_from_service_authority(monkeypatch):
    data = payloads()
    for value in data.values():
        value.pop("quality_status")
    install(monkeypatch, data)
    out = resolve()
    assert out["source_authority"] == "raster-service"
    assert out["quality_status"] == "unknown"
    assert out["status"] == "degraded"
    assert not out["water_stress"]["confirmation_available"]


def test_every_request_keeps_tenant_scope(monkeypatch):
    calls = []
    install(monkeypatch, payloads(), calls)
    resolve()
    assert len(calls) == 4
    assert all(field == "field-a" and args["tenant_id"] == "tenant-a" for field, args in calls)


def test_no_provider_fallback_or_invented_master(monkeypatch):
    data = payloads()
    data["ndvi"] = RuntimeError("provider unavailable")
    install(monkeypatch, data)
    assert resolve() is None


def test_metadata_uses_bounded_safe_fields(monkeypatch):
    data = payloads()
    data["msi"].update(
        valid_pixel_ratio=float("nan"),
        coverage_ratio=2,
        source_uri="https://example.invalid/?token=not-forwarded",
    )
    install(monkeypatch, data)
    out = resolve()
    record = out["index_provenance"]["msi"]
    assert record["valid_pixel_ratio"] is None and record["coverage_ratio"] is None
    assert "source_uri" not in record
    json.dumps(out, allow_nan=False)


def test_empty_field_does_not_call_transport(monkeypatch):
    calls = []
    install(monkeypatch, payloads(), calls)
    assert (
        asyncio.run(resolver.resolve_canonical_spectral_state(tenant_id="tenant-a", field_id=""))
        is None
    )
    assert calls == []


def _nested_reply():
    """Shape of the real raster wire: provenance is nested, asset id is not in it."""
    return {
        "real_data": True,
        "source": "sentinel2_l2a",
        "field_id": "field-a",
        "index": "ndvi",
        "date": "2026-10-27",
        "stats": {"mean": 0.5},
        "grid_identity": {"geometry_revision": 7},
        "indicator_product": {
            "field_id": "field-a",
            "index": "ndvi",
            "quality_gate_passed": True,
            "estimated": False,
            "provenance": {
                "scene_id": "scene-native",
                "acquisition_datetime": "2026-10-27T08:30:00Z",
                "algorithm_version": "native-algorithm",
                "processing_version": "native-processing",
                "qa_mask_version": "native-mask",
                "input_checksum": "native-checksum",
                "source_uri": "s3://private-bucket/private-key",
            },
        },
    }


def test_real_nested_wire_keeps_owner_lineage_without_minting_asset_ids(monkeypatch):
    install(monkeypatch, {"ndvi": _nested_reply()})
    out = resolve()
    record = out["index_provenance"]["ndvi"]
    assert record["scene_id"] == "scene-native"
    assert record["geometry_revision"] == 7
    assert record["acquisition_date"] == "2026-10-27"
    assert record["algorithm_version"] == "native-algorithm"
    assert record["processing_version"] == "native-processing"
    assert record["qa_mask_version"] == "native-mask"
    assert record["input_checksum"] == "native-checksum"
    assert record["asset_id"] is None and record["product_id"] is None
    assert out["evidence_ids"] == ["scene-native"]
    assert "source_uri" not in record and not record["metadata_independently_authenticated"]
    assert record["quality_basis"] == "raster_quality_gate"


@pytest.mark.parametrize(
    "key,value",
    [
        ("scene_id", "a-different-scene"),
        ("date", "2026-10-26"),
        ("date", "2026-10-27T10:00:00Z"),
        ("geometry_revision", 8),
        ("algorithm_version", "different"),
        ("processing_version", "different"),
        ("qa_mask_version", "different"),
        ("input_checksum", "different"),
    ],
)
def test_nested_and_legacy_conflicting_lineage_cannot_authorize_ndvi(monkeypatch, key, value):
    body = _nested_reply()
    body[key] = value
    install(monkeypatch, {"ndvi": body})
    assert resolve() is None


@pytest.mark.parametrize("key,value", [("field_id", "other-field"), ("index", "ndmi")])
def test_conflicting_nested_product_scope_is_rejected(monkeypatch, key, value):
    body = _nested_reply()
    body["indicator_product"][key] = value
    install(monkeypatch, {"ndvi": body})
    assert resolve() is None


def test_consistent_legacy_identity_is_preserved_and_secondary_conflict_is_not_borrowed(
    monkeypatch,
):
    body = _nested_reply()
    body.update(scene_id="scene-native", geometry_revision="7", asset_id="legacy-asset")
    conflicting = {
        **body,
        "index": "ndmi",
        "scene_id": "other",
        "indicator_product": {**body["indicator_product"], "index": "ndmi"},
    }
    install(monkeypatch, {"ndvi": body, "ndmi": conflicting})
    out = resolve()
    assert out["indices"]["ndmi"] is None
    assert out["index_provenance"]["ndvi"]["asset_id"] == "legacy-asset"
    assert out["evidence_ids"] == ["scene-native", "legacy-asset"]


def test_conflicting_nested_product_day_is_rejected(monkeypatch):
    body = _nested_reply()
    body["indicator_product"]["date"] = "2026-10-28"
    install(monkeypatch, {"ndvi": body})
    assert resolve() is None


@pytest.mark.parametrize("legacy", [None, "2026-10-27T11:30:00+03:00"])
def test_nested_instant_and_equivalent_legacy_instant_keep_the_same_scene(monkeypatch, legacy):
    body = _nested_reply()
    body["date"] = legacy
    install(monkeypatch, {"ndvi": body})
    record = resolve()["index_provenance"]["ndvi"]
    assert record["acquisition_date"] == (legacy or "2026-10-27T08:30:00Z")
    assert record["scene_id"] == "scene-native"


def test_day_alias_cannot_hide_conflicting_nested_instants(monkeypatch):
    body = _nested_reply()
    body["indicator_product"]["date"] = "2026-10-27T09:30:00Z"
    install(monkeypatch, {"ndvi": body})
    assert resolve() is None


@pytest.mark.parametrize("key,wrong", [("field_id", "other-field"), ("index", "ndmi")])
@pytest.mark.parametrize("top", ["absent", "same_wrong"])
def test_any_explicit_scope_must_match_the_requested_field_and_index(monkeypatch, key, wrong, top):
    body = _nested_reply()
    body["indicator_product"][key] = wrong
    body["quality_status"] = "validated"  # even an explicit legacy quality cannot excuse scope
    if top == "absent":
        del body[key]
    else:
        body[key] = wrong
    install(monkeypatch, {"ndvi": body})
    assert resolve() is None


def test_top_scope_absence_preserves_compatible_nested_and_legacy_observations(monkeypatch):
    body = _nested_reply()
    for key in ("field_id", "index"):
        del body[key]
    body["quality_status"] = "validated"
    install(monkeypatch, {"ndvi": body})
    assert resolve()["index_provenance"]["ndvi"]["scene_id"] == "scene-native"


@pytest.mark.parametrize(
    "captured,valid",
    [
        ("2026-10-27T11:30:00+03:00", True),
        ("2026-10-28T08:30:00Z", False),
        ("2026-10-27T09:30:00Z", False),
    ],
)
def test_capture_and_acquisition_identify_one_instant(monkeypatch, captured, valid):
    body = _nested_reply()
    body["indicator_product"]["provenance"]["capture_datetime"] = captured
    install(monkeypatch, {"ndvi": body})
    assert (resolve() is not None) is valid
