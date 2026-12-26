"""Batch identity, QA, ordering and public all_fields compatibility."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import main
import pytest
import vegetation_runtime as runtime
from fastapi import HTTPException
from routers import analysis

pytestmark = pytest.mark.unit


def _point(fid):
    return {
        "datetime": datetime.now(UTC).date().isoformat(),
        "scene_id": f"scene_{fid}",
        "mean": 0.0,
        "real_data": True,
        "quality_gate_passed": True,
        "valid_pixel_ratio": 0.75,
        "coverage_ratio": None,
        "cloud_pct": 0,
    }


def _wire(monkeypatch, catalog, mutate=None):
    calls = []
    clients = []
    original = httpx.AsyncClient

    def handler(req):
        assert req.method == "POST"
        assert req.url.path == "/internal/v1/ndvi/current-batch"
        assert req.headers["x-tenant-id"] == "t"
        assert req.headers["x-agent-token"] == "service"
        assert "authorization" not in req.headers
        ids = json.loads(req.content)["field_ids"]
        calls.append(ids)
        body = {
            "tenant_id": "t",
            "index": "ndvi",
            "observations": [
                {"field_id": fid, "point": None if fid == "empty" else _point(fid)}
                for fid in reversed(ids)
            ],
        }
        if mutate:
            response = mutate(body)
            if isinstance(response, httpx.Response):
                return response
        return httpx.Response(200, json=body)

    def factory(**kwargs):
        client = original(transport=httpx.MockTransport(handler), **kwargs)
        clients.append(client)
        return client

    async def fields(tenant):
        assert tenant == "t"
        return catalog

    async def forbidden(*args, **kwargs):
        pytest.fail("must not retry with per-field reads")

    monkeypatch.setattr(runtime, "VEGETATION_NDVI_BATCH_READ", True)
    monkeypatch.setattr(runtime, "RASTER_SERVICE_TOKEN", "service")
    monkeypatch.setattr(runtime.httpx, "AsyncClient", factory)
    monkeypatch.setattr(main, "list_fields_from_platform", fields)
    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": "t"})
    monkeypatch.setattr(main, "_current_ndvi_from_raster", forbidden)
    return calls, clients


def test_batch_order_deduplication_null_and_zero(monkeypatch):
    ids = [f"f_{i}" for i in range(100)] + ["empty", "AB-1", "f_0"]
    calls, clients = _wire(monkeypatch, [{"field_id": fid, "tenant_id": "t"} for fid in ids])
    out = asyncio.run(analysis.all_fields(token=None))
    assert len(clients) == 1 and clients[0].is_closed
    assert calls == [ids[:100], ids[100:102]]
    assert out["count"] == len(ids) and out["real_data"] is False
    assert [row["field_id"] for row in out["fields"]] == ids
    for row in out["fields"]:
        if row["field_id"] == "empty":
            assert row["ndvi"] is None and not row["available"] and not row["real_data"]
        else:
            assert row["ndvi"] == 0 and row["available"] and row["real_data"]
            assert row["scene_id"] == "scene_" + row["field_id"]


def _with_row(**patch):
    def change(body):
        body["observations"][0].update(patch)

    return change


def test_unreadable_image_costs_only_its_own_field(monkeypatch, caplog):
    catalog = [{"field_id": fid} for fid in ("a", "empty")]
    _wire(monkeypatch, catalog, _with_row(reason="raster_image_unreadable"))
    out = asyncio.run(analysis.all_fields(token=None))
    assert [row["available"] for row in out["fields"]] == [True, False]
    assert "empty: its newest image cannot be read" in caplog.text


@pytest.mark.parametrize(
    "patch",
    [
        {"reason": "something_else"},
        {"reason": "raster_image_unreadable", "error": "x"},
        {"reason": "raster_image_unreadable", "point": _point("empty")},
        {"error": "raster_image_unreadable"},
    ],
)
def test_no_other_addition_to_a_row_is_taken_for_an_answer(monkeypatch, patch):
    _wire(monkeypatch, [{"field_id": "a"}, {"field_id": "empty"}], _with_row(**patch))
    with pytest.raises(HTTPException) as error:
        asyncio.run(analysis.all_fields(token=None))
    assert error.value.status_code == 502


@pytest.mark.parametrize(
    "patch",
    [
        {"scene_id": " "},
        {"valid_pixel_ratio": None},
        {"valid_pixel_ratio": 0},
        {"mean": 10**400},
        {"mean": True},
        {"coverage_ratio": 1.1},
        {"cloud_pct": -1},
        {"tenant_id": "other"},
        {"index": "ndmi"},
        {"field_id": "other"},
        {"synthetic": True},
        {"degraded": True},
        {"estimated": True},
        {"real_data": 1},
        {"quality_gate_passed": False},
        {"available": False},
        {"datetime": "2099-01-01"},
        {"datetime": "2024-02-31"},
        {"datetime": "2000-12-01"},
        {"datetime": "2026-01-01T00:00Z"},
    ],
)
def test_invalid_point_fails_closed(monkeypatch, patch):
    calls, clients = _wire(
        monkeypatch, [{"id": "f"}], lambda b: b["observations"][0]["point"].update(patch)
    )
    with pytest.raises(HTTPException) as e:
        asyncio.run(analysis.all_fields(token=None))
    assert e.value.status_code == 502 and calls == [["f"]] and clients[0].is_closed


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b.update(tenant_id="other"),
        lambda b: b.update(index="wrong"),
        lambda b: b.update(synthetic=True),
        lambda b: b["observations"].pop(),
        lambda b: b["observations"][0].update(field_id="foreign"),
        lambda b: b["observations"][0].update(field_id=b["observations"][1]["field_id"]),
        lambda b: b["observations"][0].update(tenant_id="foreign"),
        lambda b: b["observations"][0].pop("point"),
        lambda b: b.update(partial=True),
        lambda b: b.update(error="cut short"),
        lambda b: b["observations"][0].update(point=None, error="read failed"),
        lambda b: b["observations"][0]["point"].pop("quality_gate_passed"),
        lambda b: b["observations"][0]["point"].pop("real_data"),
        lambda b: httpx.Response(200, text="bad json"),
        lambda b: httpx.Response(403),
        lambda b: httpx.Response(503),
    ],
)
def test_batch_failure_never_fans_out(monkeypatch, mutate):
    calls, clients = _wire(monkeypatch, [{"id": "a"}, {"id": "b"}], mutate)
    with pytest.raises(HTTPException) as e:
        asyncio.run(analysis.all_fields(token=None))
    assert e.value.status_code in {502, 503}
    assert calls == [["a", "b"]] and clients[0].is_closed


@pytest.mark.parametrize(
    "bad",
    [
        {"id": "a", "field_id": "b"},
        {"id": "a", "tenant_id": "other"},
        {"id": "a" * 51},
        {"id": "a/b"},
        {"id": " a"},
        {"id": 123},
        {"id": ""},
    ],
)
def test_conflicting_catalog_rejected_before_first_chunk(monkeypatch, bad):
    calls, _ = _wire(monkeypatch, [{"id": str(i)} for i in range(100)] + [bad])
    with pytest.raises(HTTPException) as e:
        asyncio.run(analysis.all_fields(token=None))
    assert e.value.status_code == 502 and not calls


def test_boundary_day(monkeypatch):
    def change(body):
        day = datetime.now(UTC).date() - timedelta(days=45)
        body["observations"][0]["point"]["datetime"] = day.isoformat()

    _wire(monkeypatch, [{"id": "f"}], change)
    assert asyncio.run(analysis.all_fields(token=None))["real_data"] is True


def test_no_token_no_network(monkeypatch):
    calls, _ = _wire(monkeypatch, [{"id": "f"}])
    monkeypatch.setattr(runtime, "RASTER_SERVICE_TOKEN", "")
    with pytest.raises(HTTPException) as e:
        asyncio.run(analysis.all_fields(token=None))
    assert e.value.status_code == 503 and not calls


def _wire_catalog(monkeypatch, payload):
    original = httpx.AsyncClient

    def handler(req):
        assert req.method == "GET" and req.url.path == "/internal/fields"
        assert req.headers["x-tenant-id"] == "t" and req.headers["x-tenant-assertion"]
        return httpx.Response(200, content=payload)

    async def forbidden(*args, **kwargs):
        pytest.fail("incomplete or empty catalog must not trigger raster reads")

    monkeypatch.setattr(runtime, "VEGETATION_NDVI_BATCH_READ", True)
    monkeypatch.setattr(runtime, "FIELD_SERVICE_URL", "http://fields.test")
    monkeypatch.setattr(runtime, "FIELD_SERVICE_TENANT_ASSERTION_KEY", "k" * 32)
    monkeypatch.setattr(runtime, "RASTER_SERVICE_TOKEN", "service")
    monkeypatch.setattr(main, "_verify_claims", lambda token: {"tenant_id": "t"})
    monkeypatch.setattr(main, "_current_ndvi_from_raster", forbidden)
    monkeypatch.setattr(
        runtime.httpx,
        "AsyncClient",
        lambda **kw: original(transport=httpx.MockTransport(handler), **kw),
    )


@pytest.mark.parametrize(
    "payload",
    [
        b"{",
        b"null",
        b"{}",
        b'{"fields": null}',
        b'{"fields": {}}',
        b'[{"field_id":"f"},null]',
        b'{"items":[{"id":"f"},42]}',
        b'{"tenant_id":"other","fields":[]}',
        b'{"fields":[],"items":[{"id":"f"}]}',
        b'{"fields":[],"count":false}',
        b'{"fields":[],"total":1}',
        b'{"data":[],"has_more":true}',
        b'{"fields":[],"next_cursor":"page2"}',
        b'{"fields":[],"error":"catalog offline"}',
        b'{"items":[],"success":false}',
        b'{"fields":[{"field_id":"f"}],"partial":true}',
        b'{"fields":[{"field_id":"f"}],"truncated":true}',
        b'{"fields":[{"field_id":"f"}],"next":"p2"}',
        b'{"fields":[{"field_id":"f"}],"total_count":9}',
        b'{"fields":[{"field_id":"f"}],"errors":["x"]}',
        b'{"fields":[{"field_id":"f"}],"status":"error"}',
        b'{"fields":[{"field_id":"f"}],"degraded":true}',
    ],
)
def test_invalid_catalog_never_produces_partial_or_empty_success(monkeypatch, payload):
    _wire_catalog(monkeypatch, payload)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(analysis.all_fields(token=None))
    assert exc.value.status_code == 502 and exc.value.detail == "invalid_field_catalog"


def test_with_the_switch_off_the_catalog_is_read_as_before(monkeypatch):
    """The switch is how the batch is withdrawn: off, it may not refuse a list it used to serve."""
    rows = [
        {"id": 5, "field_id": "5"},
        {"id": "", "field_id": "a"},
        {"field_id": "b", "tenant_id": None},
        {"id": " c "},
        {"name": "nameless"},
    ]
    _wire_catalog(monkeypatch, json.dumps({"fields": rows, "truncated": True}).encode())
    monkeypatch.setattr(runtime, "VEGETATION_NDVI_BATCH_READ", False)

    async def nothing(*args, **kwargs):
        return None, "NO_VALIDATED_NDVI_ASSET"

    monkeypatch.setattr(main, "_current_ndvi_from_raster", nothing)
    result = asyncio.run(analysis.all_fields(token=None))
    assert [f["field_id"] for f in result["fields"]] == ["5", "a", "b", "c"]


def test_valid_empty_catalog_is_not_an_outage(monkeypatch):
    _wire_catalog(monkeypatch, b"[]")
    result = asyncio.run(analysis.all_fields(token=None))
    assert result["count"] == 0 and result["fields"] == []


@pytest.mark.parametrize("key", ["items", "fields", "data"])
def test_batch_catalog_accepts_complete_legacy_envelopes(monkeypatch, key):
    fields = [{"field_id": "f"}]
    envelope = {key: fields, "tenant_id": "t", "count": 1, "total": 1}
    _wire_catalog(monkeypatch, json.dumps(envelope).encode())
    assert asyncio.run(runtime.list_fields_from_platform("t")) == fields


@pytest.mark.parametrize("status", [404, 500, 503])
def test_raster_that_does_not_serve_the_batch_is_unavailable_not_invalid(monkeypatch, status):
    """Lab 2091-v1, V06: with this switch on and raster's off, raster answers 404; here that is a 503."""
    refusal = httpx.Response(status, json={"detail": "batch_read_disabled"})
    _wire(monkeypatch, [{"field_id": "a"}], lambda body: refusal)
    with pytest.raises(HTTPException) as error:
        asyncio.run(analysis.all_fields(token=None))
    assert (error.value.status_code, error.value.detail) == (503, "raster_batch_unavailable")
